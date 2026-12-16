# 资源访问层封装 Kubernetes 客户端、命名空间和归属校验。
# 业务流程通过同一资源层获得 Deployment、Service、指标和 Job API。
# 每次连接会建立独立的 API 客户端，并在操作结束后释放连接。
# 应用归属用标签标识，子资源再以 owner reference 记录父 Deployment。
# 拥有同名并不能证明是同一个 Kubernetes 对象。
# 资源 UID 在对象重建后会变化，可以用来识别旧的关联。
from contextlib import contextmanager
import json
import os

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException
from urllib3.exceptions import HTTPError


# 所有平台操作限定到统一命名空间。
# managed-by 让列表与清理仅选择由平台管理的应用。
# name 把 Deployment、Pod、Service 与 HPA 关联到同一个应用名。
# part-of 用于进一步区分商城组件与普通应用。
# access 注解约定外部入口由本地转发提供，内部调用走集群网络。
# 请求超时由连接阶段和读取阶段组成，防止页面无限等待。
NAMESPACE = "kubelab"
MANAGED_BY = "app.kubernetes.io/managed-by"
MANAGER = "kubelab"
APP_NAME = "app.kubernetes.io/name"
PART_OF = "app.kubernetes.io/part-of"
ACCESS_ANNOTATION = "kubelab.io/access"
LOCAL_ACCESS = "local"
INTERNAL_ACCESS = "internal"
# Prometheus 使用标准注解发现需要抓取的 Pod。
# 平台创建的工作负载统一写入，端口和路径随部署参数确定。
SCRAPE_ANNOTATION = "prometheus.io/scrape"
SCRAPE_PORT_ANNOTATION = "prometheus.io/port"
SCRAPE_PATH_ANNOTATION = "prometheus.io/path"
METRICS_PATH = "/metrics"
CPU_REQUEST = "100m"
REQUEST_TIMEOUT = (3, 5)
API_ERRORS = (ApiException, HTTPError)


# 业务层错误保留适用于页面和 JSON API 的状态码。
# 默认 503 表示平台目前无法完成与集群有关的动作。
# 具体冲突、无权限和找不到对象由调用处报告不同状态码。
class ClusterError(Exception):
    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


# 尝试优先使用 Kubernetes 返回的结构化 message。
# 代理或网络层可能产生非 JSON 响应，此时使用通用提示或 reason。
# 客户端可修复的状态码原样映射，方便区分重试与更改配置。
# 无法访问 API 时，页面无需暴露底层 Python 连接异常才能提示问题。
def api_error(action: str, error: Exception) -> ClusterError:
    if isinstance(error, ApiException):
        try:
            body = json.loads(error.body or "{}")
        # body 来源可能是准入拦截器、反向代理或 Kubernetes 本身。
        # 将非字典 JSON 也当成无法提取结构化消息的情况。
        # action 结合服务端诊断，便于区分读状态、创建与清理。
        except (ValueError, TypeError):
            body = {}
        message = body.get("message") if isinstance(body, dict) else None
        detail = message or error.reason or "Kubernetes API 请求失败"
        status = error.status if error.status in (401, 403, 404, 409, 422) else 503
        return ClusterError(f"{action}失败（HTTP {error.status}）：{detail}", status)
    return ClusterError(f"{action}失败，无法连接 Kubernetes API。请检查本地集群。")


# 统一标签使创建和列表查询采用同一套约定。
# 即使两种资源同名，应用标签仍可用来检查关联是否一致。
def managed_labels(name: str) -> dict[str, str]:
    return {MANAGED_BY: MANAGER, APP_NAME: name}


# Pod 模板携带 Prometheus 抓取注解，由集群内服务发现读取。
# 端口来自实际容器监听端口，应用若未提供 /metrics 仅影响该采集目标。
# 三个抓取注解放在 Pod 模板，变化会随下一次 Deployment 发布生效。
# 抓取使用容器提供的 HTTP 端口，可以直接观察每个 Pod。
# Prometheus 从 Pod 的元数据发现抓取地址和路径。
# 没有暴露指标的镜像会在目标页面反映为抓取失败。
def scrape_annotations(port: int) -> dict[str, str]:
    return {
        SCRAPE_ANNOTATION: "true",
        SCRAPE_PORT_ANNOTATION: str(port),
        SCRAPE_PATH_ANNOTATION: METRICS_PATH,
    }


# 读、改、删前都检查资源归属。
# 正在删除的对象不能被部署重试复用，以免下一步创建悬挂的资源。
# 所有权标签来自对象元数据，不能凭调用参数推断。
# 此检查只接受本平台明确管理的对象。
# 正在结束的对象需要先完成回收，才能被新一轮部署替代。
def require_managed(resource, kind: str) -> None:
    metadata = resource.metadata
    if (metadata.labels or {}).get(MANAGED_BY) != MANAGER:
        raise ClusterError(f"{kind} {metadata.name} 不归 KubeLab 管理。", 409)
    if metadata.deletion_timestamp:
        raise ClusterError(f"{kind} {metadata.name} 正在删除，请稍后重试。", 409)


# owner ref 保存 API 版本、资源类型、名称与唯一 UID。
# 父对象删除后，Kubernetes 垃圾回收器可以跟踪这些从属对象。
# UID 可以排除同名重建的父对象，名称主要供诊断使用。
def deployment_owner(deployment: client.V1Deployment) -> dict[str, str]:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "name": deployment.metadata.name,
        "uid": deployment.metadata.uid,
    }


# 若资源已有 Deployment owner ref，它必须对应当前 Deployment UID。
# 严格要求必须存在 owner reference 的场景由各调用方另行校验。
# 这样读取已有资源与执行删除可采用各自需要的约束。
def require_same_deployment(resource, deployment: client.V1Deployment) -> None:
    for owner in resource.metadata.owner_references or []:
        # Kubernetes owner 列表可能还含有其他类型的引用。
        # 只对 Deployment 父对象核对 UID，以配合业务资源类型。
        if owner.kind == "Deployment" and owner.uid != deployment.metadata.uid:
            raise ClusterError(f"资源 {resource.metadata.name} 属于另一份 Deployment。", 409)


# 同一个资源实例向各个 Kubernetes API 分组共享 HTTP 配置。
# context 用于为用户显示连接对象，也用于向 kubectl 指定正确入口。
# 指标使用聚合 API，通过自定义对象客户端读取。
# Job 由 Batch API 管理，与 Deployment 使用不同客户端。
class ManagedResources:
    namespace = NAMESPACE

    def __init__(self, api_client: client.ApiClient, context: str):
        # AppsV1Api 负责 Deployment，CoreV1Api 负责常规核心资源。
        # AutoscalingV2Api 提供带 Resource 目标和控制器条件的 HPA。
        # 批处理和指标使用各自的发现路径。
        self.context = context
        self.apps = client.AppsV1Api(api_client)
        self.core = client.CoreV1Api(api_client)
        # EndpointSlice 表示 Service 发现的实际后端，与 Pod 列表状态分别读取。
        self.discovery = client.DiscoveryV1Api(api_client)
        self.autoscaling = client.AutoscalingV2Api(api_client)
        self.batch = client.BatchV1Api(api_client)
        self.metrics = client.CustomObjectsApi(api_client)

    # 列表结合限定命名空间与 managed-by 标签。
    # 名称排序让 UI 展示稳定，批量清理采用同样顺序也便于核对。
    # 单对象读取仍校验归属，因为查询单项时 API 不接受标签过滤。
    def list_deployments(self) -> list[client.V1Deployment]:
        result = self.apps.list_namespaced_deployment(
            self.namespace, label_selector=f"{MANAGED_BY}={MANAGER}", _request_timeout=REQUEST_TIMEOUT,
        )
        return sorted(result.items, key=lambda item: item.metadata.name)

    def deployment(self, name: str) -> client.V1Deployment:
        deployment = self.apps.read_namespaced_deployment(
            name, self.namespace, _request_timeout=REQUEST_TIMEOUT,
        # 按名称读取返回完整 Deployment，供状态和创建配套资源使用。
        # 调用方可以读取其中的标签、模板和 resourceVersion。
        )
        require_managed(deployment, "Deployment")
        return deployment

    def service(self, name: str) -> client.V1Service:
        # Service 读取沿用同样的管理标签检验。
        # 访问方式由调用方从 Service 的元数据决定。
        service = self.core.read_namespaced_service(name, self.namespace, _request_timeout=REQUEST_TIMEOUT)
        require_managed(service, "Service")
        return service

    def list_services(self) -> list[client.V1Service]:
        result = self.core.list_namespaced_service(
            self.namespace, label_selector=f"{MANAGED_BY}={MANAGER}", _request_timeout=REQUEST_TIMEOUT,
        )
        return result.items

    # 初次部署时命名空间可能尚未建立。
    # 只在 404 时创建；权限和连接异常必须交给调用方。
    # 两个并发部署可能在读取之后都尝试创建命名空间。
    # 收到 409 时重新读集群现有对象，继续检查状态。
    # 如果命名空间正在删除，停止创建资源并留待后续重试。
    def ensure_namespace(self) -> None:
        try:
            namespace = self.core.read_namespace(self.namespace, _request_timeout=REQUEST_TIMEOUT)
        # 对已存在的命名空间只检查当前对象。
        # 请求使用固定的命名空间名，避免受到当前 kubectl namespace 的影响。
        # 两个客户端同时初始化时，集群会保证命名空间名称唯一。
        except ApiException as error:
            if error.status != 404:
                raise
            try:
                # 创建并发会通过冲突响应进行同步。
                # 重新读取命名空间后仍然检查 deletionTimestamp。
                namespace = self.core.create_namespace(
                    {"metadata": {"name": self.namespace}}, _request_timeout=REQUEST_TIMEOUT,
                )
            except ApiException as conflict:
                if conflict.status != 409:
                    raise
                namespace = self.core.read_namespace(self.namespace, _request_timeout=REQUEST_TIMEOUT)
        if namespace.metadata.deletion_timestamp:
            raise ClusterError(f"命名空间 {self.namespace} 正在删除，请稍后重试。", 409)

    # 读或创建的语义对 Deployment、Service 共用。
    # 先取同名对象再检查，在已成功部署的商城重试中避免覆盖配置。
    # 返回布尔值只是表示本次是否创建，业务层还要核对对象规格。
    def ensure_deployment(self, body: dict) -> tuple[client.V1Deployment, bool]:
        return self._get_or_create(
            self.apps.read_namespaced_deployment, self.apps.create_namespaced_deployment, body,
        )

    def ensure_service(self, body: dict) -> tuple[client.V1Service, bool]:
        return self._get_or_create(self.core.read_namespaced_service, self.core.create_namespaced_service, body)

    # 读取优先避免每次稳定部署都发创建请求。
    # 只在确实不存在时写入新对象。
    # 创建发生并发冲突时，采用集群中最终存在的版本继续所有权检查。
    # 读取之后统一检查 managed-by、删除状态和全部预期标签。
    # 标签条件必须全部成立，以免把其他商城或应用资源编入自己的流程。
    # 同名冲突时上层会显示失败且保留其他已完成的步骤。
    def _get_or_create(self, read, create, body):
        metadata = body["metadata"]
        name = metadata["name"]
        created = False
        try:
            resource = read(name, self.namespace, _request_timeout=REQUEST_TIMEOUT)
        except ApiException as error:
            if error.status != 404:
                # 副本与关联资源的状态以 Kubernetes 返回为准。
                # 带 create 标记的结果表示本次调用明确创建了资源。
                raise
            try:
                resource = create(self.namespace, body, _request_timeout=REQUEST_TIMEOUT)
                # 创建成功后保留服务器返回的对象，供业务层使用它的 UID。
                # 冲突分支返回重新读到的对象，绝不把该对象标为本次新建。
                # 相同资源创建结果的差别由布尔值传递给部署详情。
                created = True
            except ApiException as conflict:
                if conflict.status != 409:
                    raise
                resource = read(name, self.namespace, _request_timeout=REQUEST_TIMEOUT)

        # 归属检查位于读取和创建的汇合点。
        # 验证所有需要的标签，允许 Kubernetes 和其他控制器附加无关标签。
        # 预期对象正在清理时让重试显式等待，避免同名回收竞争。
        require_managed(resource, body["kind"])
        labels = resource.metadata.labels or {}
        if any(labels.get(key) != value for key, value in metadata["labels"].items()):
            raise ClusterError(f"同名 {body['kind']} {name} 的应用归属标识不符。", 409)
        return resource, created


@contextmanager
# 显式读取 KUBELAB_KUBE_CONTEXT，因此常用 kubectl 当前上下文可以保持原样。
# KUBECONFIG 可指向演示专用配置，默认使用 Kubernetes 客户端配置路径。
# persist_config=False 让平台加载配置时不把凭据更新写回用户文件。
# 无法解析配置时，在真正调用 API 之前给出明确上下文提示。
# 上下文管理器保证请求结束或异常时关闭 ApiClient。
def connect():
    context = os.environ.get("KUBELAB_KUBE_CONTEXT", "minikube")
    try:
        api_client = config.new_client_from_config(
            config_file=os.environ.get("KUBECONFIG"), context=context, persist_config=False,
        # 加载配置时显式指定 context，避免误连接终端当前切换的集群。
        # 错误发生在 HTTP 请求之前时提供配置提示，便于单独诊断。
        )
    except (ConfigException, OSError, ValueError) as error:
        raise ClusterError(f"无法加载 Kubernetes 上下文 {context}，请检查 Minikube 和 kubeconfig。") from error

    with api_client:
        yield ManagedResources(api_client, context)
