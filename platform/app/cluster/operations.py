"""Kubernetes operations owned by the cluster resource module.

The HTTP layer uses plain dictionaries so the UI can consume these responses
without depending on Kubernetes client model classes.
"""

# 这里的返回对象供 HTML 页面和 JSON API 共用。
# 读取路径保持只读，首次资源写入时才会准备命名空间。
# 部署和删除都需要检查同名对象与归属，并允许重复查询状态。
# 每个应用关联 Deployment、Service 和可选 HPA。
# 实际调度、就绪判定和资源回收都由 Kubernetes 控制器完成。
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from kubernetes.client.exceptions import ApiException

from app.cluster.resources import (
    ACCESS_ANNOTATION,
    API_ERRORS,
    APP_NAME,
    CPU_REQUEST,
    LOCAL_ACCESS,
    MANAGED_BY,
    MANAGER,
    PART_OF,
    REQUEST_TIMEOUT,
    ClusterError,
    ManagedResources,
    deployment_owner,
    managed_labels,
    require_managed,
    require_same_deployment,
    scrape_annotations,
)

# 普通应用名需要同时满足资源名称和标签值的限制。
# 容器资源规格与商城采用同一数量级，方便本地单节点演示。
# CPU request 与 limit 分别影响指标计算和容器可用用量。
NAME_PATTERN = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?\Z")
MEMORY_REQUEST = "64Mi"
CPU_LIMIT = "500m"
MEMORY_LIMIT = "128Mi"


@dataclass(frozen=True)
class AppSpec:
    name: str
    image: str
    container_port: int
    replicas: int = 1

    # 统一校验 HTML 表单和 JSON API 提供的一组部署参数。
    # 先拒绝名称非法的对象，防止在资源尚未创建时出现半套配置。
    # 对镜像检查空白；镜像真实可用性由容器运行时处理。
    # 容器端口同时用于服务和 TCP 就绪探针，需符合端口范围。
    # 副本数上限来自 Kubernetes API 的整数类型约束。
    def __post_init__(self):
        if len(self.name) > 63 or not NAME_PATTERN.fullmatch(self.name):
            # 名称首尾必须是字母或数字，兼容 Service 和标签选择器。
            # 统一长度限制也让派生的 Kubernetes 资源名称保持可预测。
            raise ClusterError("应用名称须为 1–63 位小写字母、数字或连字符，且首尾不能为连字符。", 422)
        if not self.image or self.image.strip() != self.image or any(char.isspace() for char in self.image):
            raise ClusterError("请填写不含空格的镜像地址。", 422)
        if type(self.container_port) is not int or not 1 <= self.container_port <= 65535:
            raise ClusterError("容器端口须为 1–65535 的整数。", 422)
        if type(self.replicas) is not int or not 1 <= self.replicas <= 2_147_483_647:
            raise ClusterError("初始副本数须为正整数。", 422)


# 控制器可能还未写入条件，Unknown 供 UI 区别于明确的 False。
# 相同条件提取逻辑也用于 Node 和 Pod 的就绪数据。
def _condition(conditions, name: str) -> str:
    return next((item.status for item in conditions or [] if item.type == name), "Unknown")


# Pod 刚创建时可能没有容器状态。
# Waiting 与 Terminated 中的原因通常比 Pod 顶层状态更具体。
# 优先展示等待中的容器原因，便于说明拉镜像和启动失败。
# Pod phase 和 Ready 是独立的信号，运行中的 Pod 也可能不就绪。
# 容器重启数合并到整 Pod，应用详情仍显示 Pod 的名称与节点。
# 容器字段缺失时使用 Pod 顶层诊断作为退路。
def _pod_status(pod) -> dict:
    status = pod.status
    container_statuses = status.container_statuses or [] if status else []
    # 容器可能更换状态，因此每次读取重新取出最能说明原因的条目。
    # 诊断区域显示一个代表性原因，其余条件可通过 Kubernetes 查看。
    # 读取容器状态字段均支持初始启动时的缺失值。
    waiting = next(
        (item.state.waiting for item in container_statuses if item.state and item.state.waiting), None,
    )
    terminated = next(
        (item.state.terminated for item in container_statuses if item.state and item.state.terminated), None,
    )
    return {
        "name": pod.metadata.name,
        "app": (pod.metadata.labels or {}).get(APP_NAME),
        "node": pod.spec.node_name if pod.spec else None,
        "phase": status.phase if status else "Unknown",
        "ready": _condition(status.conditions if status else None, "Ready"),
        "restarts": sum(item.restart_count or 0 for item in container_statuses),
        "reason": (waiting.reason if waiting else None) or (terminated.reason if terminated else None)
                  or (status.reason if status else None),
        "message": (waiting.message if waiting else None) or (terminated.message if terminated else None)
                   or (status.message if status else None),
    }


# 把期望、当前、就绪和可用副本分开报告。
# 控制器更新 spec.replicas 之后，Pod 调度和就绪仍需时间。
# 刚创建没有 status 时用 0 表示尚无观测到的副本。
# 商城标记随状态传给页面和 JSON 客户端，便于识别应用来源。
def _deployment_status(deployment) -> dict:
    status = deployment.status
    containers = deployment.spec.template.spec.containers
    return {
        # 平台创建的主工作容器位于容器列表首项。
        # 模板更新时 Pod 状态可能稍后才会与新镜像一致。
        "name": deployment.metadata.name,
        "image": containers[0].image if containers else None,
        "desired_replicas": deployment.spec.replicas,
        "current_replicas": (status.replicas or 0) if status else 0,
        "ready_replicas": (status.ready_replicas or 0) if status else 0,
        "available_replicas": (status.available_replicas or 0) if status else 0,
        "part_of": (deployment.metadata.labels or {}).get(PART_OF),
    }


def _not_found(error: ApiException) -> bool:
    return error.status == 404


# 业务操作统一从 ManagedResources 取客户端与命名空间。
# 资源层负责名字和标签，应用层负责完整的一组关联操作。
class ClusterOperations:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    # 命名空间尚未建立可视为空列表。
    # 权限拒绝或集群连接失败仍继续报告错误，避免误显示一个空集群。
    # 这个判断让只读页面不会为了展示列表而创建命名空间。
    def _namespace_exists(self) -> bool:
        try:
            self.resources.core.read_namespace(self.resources.namespace, _request_timeout=REQUEST_TIMEOUT)
            return True
        except ApiException as error:
            if _not_found(error):
                # 只有 API 确认命名空间不存在时返回 False。
                # 调用页面会对其他错误给出集群不可用或权限提示。
                return False
            raise

    # 节点是集群级资源，因此不限定到应用命名空间。
    # Node Ready 与管理员的禁止调度设置分别显示。
    # 节点为空或暂不可用时交给概览处理，不虚构可用节点。
    def nodes(self) -> list[dict]:
        nodes = self.resources.core.list_node(_request_timeout=REQUEST_TIMEOUT).items
        return [{
            "name": node.metadata.name,
            "ready": _condition(node.status.conditions if node.status else None, "Ready"),
            "unschedulable": bool(node.spec.unschedulable) if node.spec else False,
        } for node in nodes]

    # 读取应用 Pod 时先检查 Deployment 身份。
    # Pod 查询采用 managed-by 和应用名标签，可覆盖应用的多个副本。
    # 按名称稳定排序，使页面更容易对照扩缩容前后的变化。
    # 未指定应用时使用同一命名空间内所有平台管理的 Pod。
    def pods(self, name: str | None = None) -> list[dict]:
        if not self._namespace_exists():
            return []
        # 限定应用时，找到 Deployment 后再构造应用标签选择器。
        # 集群直接执行标签筛选，避免把整个命名空间的 Pod 拉回后再筛。
        # 结果只用简单字段，便于 Jinja 页面和 JSON 编码使用。
        selector = f"{MANAGED_BY}={MANAGER}"
        if name:
            self.resources.deployment(name)
            selector += f",{APP_NAME}={name}"
        pods = self.resources.core.list_namespaced_pod(
            self.resources.namespace, label_selector=selector, _request_timeout=REQUEST_TIMEOUT,
        ).items
        return [_pod_status(pod) for pod in sorted(pods, key=lambda item: item.metadata.name)]

    # 统一输出归属平台的 Deployment，普通应用和商城都在列表可见。
    # 尚未初始化命名空间时无需调用 Deployment API 即可给出空列表。
    def apps(self) -> list[dict]:
        if not self._namespace_exists():
            return []
        return [_deployment_status(item) for item in self.resources.list_deployments()]

    # 概览可以复用页面提前读取的节点信息。
    # 节点读取完成后才声明 connected，以区分集群无应用和集群不可访问。
    # Pod 统计使用平台管理的工作负载，公共系统 Pod 不计入应用概览。
    # 运行、等待与失败分别统计，便于演示发现还未就绪的资源。
    def overview(self, nodes: list[dict] | None = None) -> dict:
        # 概览把节点 Ready 和 Pod Running 分开看，便于发现容器还在启动。
        # 调度和就绪状态都以服务器观察到的数据为准。
        if nodes is None:
            nodes = self.nodes()  # This API call also verifies that the cluster is reachable.
        apps = self.apps()
        pods = self.pods()
        return {
            "connected": True,
            "context": self.resources.context,
            "namespace": self.resources.namespace,
            "nodes": {"total": len(nodes), "ready": sum(node["ready"] == "True" for node in nodes)},
            "apps": len(apps),
            "pods": {
                "total": len(pods),
                "running": sum(pod["phase"] == "Running" for pod in pods),
                "pending": sum(pod["phase"] == "Pending" for pod in pods),
                "failed": sum(pod["phase"] == "Failed" for pod in pods),
            },
        }

    # 先读取平台管理的应用，再尝试取得同名 Service。
    # Service 缺失时仍展示 Deployment 和 Pod，用于观察部分部署结果。
    # 已存在的 Service 必须属于该 Deployment，才能显示访问入口。
    # 页面只需要路由使用的端口、类型和访问注解。
    # 事件仅为当前应用的 Pod 查询，以免混入其他应用的失败记录。
    def app(self, name: str) -> dict:
        deployment = self.resources.deployment(name)
        result = _deployment_status(deployment)
        try:
            service = self.resources.service(name)
        except ApiException as error:
            if not _not_found(error):
                raise
            service = None
        if service:
            self._require_child(service, deployment, "Service")
            # 服务详情读取还用于页面判断是否显示「打开应用」。
            # 缺失时返回空值，保留 Deployment 的其余诊断数据。
            # 不一致的关联会停止显示该条应用详情，提示资源冲突。
            result["service"] = {
                "name": service.metadata.name,
                "type": service.spec.type,
                "port": service.spec.ports[0].port if service.spec.ports else None,
                "access": (service.metadata.annotations or {}).get(ACCESS_ANNOTATION),
            }
        else:
            result["service"] = None
        result["pods"] = self.pods(name)
        result["events"] = self._pod_events({pod["name"] for pod in result["pods"]})
        return result

    # 没有可见 Pod 时直接返回空事件，避免无意义的集群 API 请求。
    # 先按 Pod 类型在服务端过滤，再按本次应用的 Pod 名称筛选。
    # 两个事件时间字段兼容集群返回的新旧事件格式。
    # 最多展示近期十条事件，使详情页在滚动更新时仍可读。
    def _pod_events(self, pod_names: set[str]) -> list[dict]:
        if not pod_names:
            return []
        events = self.resources.core.list_namespaced_event(
            self.resources.namespace, field_selector="involvedObject.kind=Pod", _request_timeout=REQUEST_TIMEOUT,
        ).items
        selected = [event for event in events if event.involved_object.name in pod_names]
        selected.sort(key=lambda event: event.last_timestamp or event.event_time
                      or event.metadata.creation_timestamp or datetime.min.replace(tzinfo=timezone.utc),
                      # 近期事件依时间倒序，优先保留最近发生的失败与恢复记录。
                      # 时间字段为空的旧事件置于列表靠后。
                      reverse=True)
        return [{"pod": item.involved_object.name, "reason": item.reason, "message": item.message,
                 "type": item.type} for item in selected[:10]]

    # 先准备命名空间，再检查可能发生同名冲突的三类资源。
    # 即便 Deployment 不存在，也可能有旧的 Service 或 HPA 占用名字。
    # 普通应用重复提交要返回冲突，方便用户决定清理或改名。
    # 只有读取返回明确的 404 才允许继续。
    # 标签同时用于 Deployment 选择器和 Pod 模板，会关联同一次部署的副本。
    # 初始副本数来自表单，后续可以由开启的 HPA 接管期望数量。
    # 镜像采用 IfNotPresent，适合已导入本地 Kubernetes 的镜像。
    def create_app(self, spec: AppSpec) -> dict:
        self.resources.ensure_namespace()
        for read, kind in (
            (self.resources.apps.read_namespaced_deployment, "Deployment"),
            (self.resources.core.read_namespaced_service, "Service"),
            (self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler, "HPA"),
        ):
            try:
                read(spec.name, self.resources.namespace, _request_timeout=REQUEST_TIMEOUT)
            except ApiException as error:
                if _not_found(error):
                    continue
                raise
            raise ClusterError(f"同名 {kind} {spec.name} 已存在，请更换应用名称或先删除原应用。", 409)

        # Deployment 创建结果包含服务关联需要的 UID。
        # 尚未创建 Service 时，Deployment 也能被 Kubernetes 调度。
        # 这一顺序使第二步可以使用真实 UID，而不是根据名字猜测归属。
        labels = managed_labels(spec.name)
        deployment = self.resources.apps.create_namespaced_deployment(
            self.resources.namespace,
            {
                "apiVersion": "apps/v1", "kind": "Deployment",
                "metadata": {"name": spec.name, "labels": labels},
                # Deployment 选择标签与 Pod 模板分开声明，但必须匹配。
                # 容器资源的请求和上限采用独立字段，以便 Kubernetes 解释。
                "spec": {
                    "replicas": spec.replicas,
                    "selector": {"matchLabels": labels},
                    # Pod 模板注解让 Prometheus 自动发现该应用并访问 /metrics。
                    # 镜像是否真正暴露指标端点由应用自身决定。
                    "template": {"metadata": {"labels": labels, "annotations": scrape_annotations(spec.container_port)},
                                 "spec": {"containers": [{
                        "name": "http", "image": spec.image, "imagePullPolicy": "IfNotPresent",
                        "ports": [{"name": "http", "containerPort": spec.container_port}],
                        # 普通 HTTP 应用可以选择任意 URL 路径，因此用 TCP 探针检查端口。
                        # 应用进程开始监听之后，Pod 才会成为 Service 的就绪后端。
                        # 平台收到就绪状态后可以安全地提供本机转发入口。
                        "readinessProbe": {"tcpSocket": {"port": "http"}, "periodSeconds": 2},
                        "resources": {"requests": {"cpu": CPU_REQUEST, "memory": MEMORY_REQUEST},
                                      "limits": {"cpu": CPU_LIMIT, "memory": MEMORY_LIMIT}},
                    }]}},
                },
            },
            _request_timeout=REQUEST_TIMEOUT,
        )
        # Service 与刚创建的 Deployment 共享标签，而不是绑定单个 Pod。
        # 默认本机访问由注解声明，ClusterIP 仍供集群内通信。
        # 从属关系采用 API 返回的 UID，避免旧同名对象误被当成新的父对象。
        try:
            self.resources.core.create_namespaced_service(
                self.resources.namespace,
                {
                    # 用命名端口标识 HTTP 约定，Service 转发给容器端口。
                    # 将端口映射设置为同一数值，倒查应用配置时可直接核对。
                    # 集群 IP 与后端地址由 Kubernetes 分配和维护。
                    "apiVersion": "v1", "kind": "Service",
                    "metadata": {"name": spec.name, "labels": labels,
                                 "annotations": {ACCESS_ANNOTATION: LOCAL_ACCESS},
                                 "ownerReferences": [deployment_owner(deployment)]},
                    "spec": {"type": "ClusterIP", "selector": labels,
                             "ports": [{"name": "http", "port": spec.container_port,
                                        # Service 端口是集群访问的稳定入口。
                                        # 端口转发与集群内服务调用都依赖同一端口映射。
                                        "targetPort": spec.container_port}]},
                },
                _request_timeout=REQUEST_TIMEOUT,
            )
        # 普通应用需要 Deployment 与 Service 都创建成功。
        # Service 创建失败时请求删除本次创建的 Deployment。
        # UID 前置条件使回滚不会删除已经由另一个请求重建的同名对象。
        # Foreground 级联会让依赖资源随该次 Deployment 实例退出。
        # 如果回滚也失败，同时保留两条诊断供使用者处理。
        # 成功返回只表明 API 接受资源，后续就绪需要查询控制器状态。
        except Exception as error:
            try:
                self.resources.apps.delete_namespaced_deployment(
                    spec.name, self.resources.namespace,
                    body={"preconditions": {"uid": deployment.metadata.uid},
                          "propagationPolicy": "Foreground"},
                    _request_timeout=REQUEST_TIMEOUT,
                # 回滚失败时原始错误会被附加到业务异常。
                # 删除请求的 UID 前置条件同正常清理路径一样保护当前对象。
                # 平台返回原始失败时，调用方可以根据状态码展示有意义的提示。
                )
            except Exception as rollback_error:
                raise ClusterError(
                    f"Service 创建失败，且 Deployment 回滚失败；请检查应用 {spec.name}。"
                    f"原错误：{error}；回滚错误：{rollback_error}。"
                ) from error
            raise
        return {"name": spec.name, "deployment": "created", "service": "created"}

    @staticmethod
    # 删除比普通读取更严格，要求归属标签和对应的 Deployment UID。
    # 仅有相同应用名标签不足以确认父子关系。
    # 显式 owner reference 使清理作用于同一套资源实例。
    def _require_child(resource, deployment, kind: str) -> None:
        require_managed(resource, kind)
        if (resource.metadata.labels or {}).get(APP_NAME) != deployment.metadata.name:
            raise ClusterError(f"{kind} {resource.metadata.name} 的应用归属不符。", 409)
        require_same_deployment(resource, deployment)
        if not any(owner.kind == "Deployment" and owner.uid == deployment.metadata.uid
                   for owner in resource.metadata.owner_references or []):
            # 缺失 owner 关系时需要人工核对资源关联。
            # 清理过程中始终保留该错误上下文的资源名称和类型。
            raise ClusterError(f"{kind} {resource.metadata.name} 缺少对应 Deployment 的归属关系。", 409)

    # Service 或 HPA 尚未创建或已删除时，允许继续处理其它对象。
    # API 错误以外的名称匹配在此处也须通过从属关系校验。
    # 先完成所有候选对象读取，再由删除流程发起请求。
    def _child(self, read, name: str, deployment, kind: str):
        try:
            resource = read(name, self.resources.namespace, _request_timeout=REQUEST_TIMEOUT)
        except ApiException as error:
            if _not_found(error):
                return None
            raise
        self._require_child(resource, deployment, kind)
        return resource

    # 删除顺序为 HPA、Service、Deployment。
    # 先验证两个子资源，避免删除一半后才发现外部同名对象。
    # 对于 HPA，额外检查伸缩目标，避免误删名字恰好相同的控制器。
    # 每一个子资源删除都带自己的 UID 前置条件。
    # 404 代表已被清理，不阻塞后面的清理步骤。
    # 子资源如果存在权限冲突或 API 错误，保留父 Deployment 以便重试。
    # 删除结果列出已经提交的步骤，并保留失败原因。
    def delete_app(self, name: str) -> dict:
        deployment = self.resources.deployment(name)
        service = self._child(self.resources.core.read_namespaced_service, name, deployment, "Service")
        hpa = self._child(self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler,
                          name, deployment, "HPA")
        if hpa and (hpa.spec.scale_target_ref.kind != "Deployment"
                    or hpa.spec.scale_target_ref.name != name):
            raise ClusterError(f"HPA {name} 的伸缩目标与应用不符。", 409)

        # 在完成预检之后才写入资源，降低发生部分删除的机会。
        # 资源实际删除可被 Kubernetes 异步处理。
        # deleted 在这里表示 API 已接受的步骤，供清理结果页显示。
        deleted = []
        errors = []
        for kind, resource, delete in (
            ("HPA", hpa, self.resources.autoscaling.delete_namespaced_horizontal_pod_autoscaler),
            ("Service", service, self.resources.core.delete_namespaced_service),
        ):
            if resource is None:
                continue
            # 子资源可能在读取后已经被控制器清理。
            # API 404 按可继续处理的情况看待，其他错误逐项收集。
            # 先检查并清理 HPA 再处理 Service，减少删除期间的控制器操作。
            try:
                delete(name, self.resources.namespace,
                       body={"preconditions": {"uid": resource.metadata.uid}},
                       _request_timeout=REQUEST_TIMEOUT)
                deleted.append(kind)
            except ApiException as error:
                if _not_found(error):
                    continue
                errors.append(f"{kind}: {error.reason or error}")
        # 任一关联资源删除失败都会保留父对象。
        # 修复权限或连接后再次提交，可以继续清理尚存在的资源。
        # 调用方能收到部分已提交的步骤，减少不必要的猜测。
        if errors:
            return {"name": name, "deleted": deleted, "success": False, "errors": errors}

        # 父对象删除使用 Foreground，由 Kubernetes 处理子对象和相关 Pod。
        # 成功仅代表删除请求已提交，Pod 终止可能仍需时间。
        # 最终状态统一返回结果对象，调用方可在 UI 中显示部分完成情况。
        try:
            self.resources.apps.delete_namespaced_deployment(
                name, self.resources.namespace,
                # 父对象删除使用预检时读到的 UID。
                # 之前仍存活的子资源会交给垃圾回收控制器处理。
                body={"preconditions": {"uid": deployment.metadata.uid},
                      "propagationPolicy": "Foreground"},
                _request_timeout=REQUEST_TIMEOUT,
            )
            deleted.append("Deployment")
        except ApiException as error:
            if not _not_found(error):
                errors.append(f"Deployment: {error.reason or error}")
        return {"name": name, "deleted": deleted, "success": not errors, "errors": errors}

    # 批量删除按原输入顺序去重。
    # 单个应用失败记录自己的原因，其他应用仍继续处理。
    # 已经删除的步骤仅由相应应用的结果负责，便于逐项核对。
    def delete_apps(self, names: list[str]) -> list[dict]:
        results = []
        for name in dict.fromkeys(names):
            try:
                results.append(self.delete_app(name))
            # 业务错误能提供更明确的资源归属提示。
            # 集群错误也写入该应用的结果行，避免中断整个批次。
            except ClusterError as error:
                results.append({"name": name, "deleted": [], "success": False, "errors": [str(error)]})
            except API_ERRORS as error:
                results.append({"name": name, "deleted": [], "success": False,
                                "errors": [getattr(error, "reason", None) or str(error)]})
        return results

    # 清理全部从已按平台归属过滤的应用列表生成候选集合。
    # 单项删除仍会再次校验子资源，避免依赖此前列表的旧快照。
    def delete_all_apps(self) -> list[dict]:
        return self.delete_apps([item["name"] for item in self.apps()])
