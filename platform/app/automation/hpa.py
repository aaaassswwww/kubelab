# 此模块把页面的副本与 CPU 设置转换为 autoscaling/v2 资源。
# 控制器回报的数据用于观察伸缩，Deployment 状态用于观察实际就绪。
# 这里的 Kubernetes 客户端与集群操作模块共享命名空间和超时设置。
# HPA 的名字与 Deployment 相同，跨类型关联通过 Deployment UID 核对。
# 同名资源可能来自之前的一次部署，因此使用 UID 区分重建前后的实例。
# 页面可以开启或修改 HPA，商城部署则复用现有配置。
# HPA 生效前须确保参与计算的容器都声明可用的 CPU request。
# CPU 用量的原始值由 Kubernetes 用 Quantity 表示。
# CPU 使用率是相对请求量的百分比，前端和目标值使用同一口径。
from dataclasses import dataclass

from kubernetes import client
from kubernetes.client.exceptions import ApiException
from kubernetes.utils.quantity import parse_quantity

from app.cluster.resources import (
    API_ERRORS,
    CPU_REQUEST,
    PART_OF,
    REQUEST_TIMEOUT,
    ClusterError,
    # ManagedResources 提供普通读写和 HPA 所需的正式 API 组。
    # PART_OF 标识商城，CPU_REQUEST 是通用的默认请求量。
    # 资源层负责识别同名、归属不符及正在删除的对象。
    ManagedResources,
    deployment_owner,
    managed_labels,
    require_managed,
    require_same_deployment,
)


# Kubernetes 副本与 CPU 百分比字段用有符号 32 位整数表示。
# 提前校验使 HTML 表单和集群错误之间有一致的反馈。
# 百分比允许超过 100，因为它可以高于请求量。
MAX_INT32 = 2_147_483_647


@dataclass(frozen=True)
class HpaConfig:
    min_replicas: int = 1
    max_replicas: int = 4
    target_cpu: int = 50

    # 表单整数即使来自 Python，布尔值也不能作为合法配置。
    # 逐字段的上界与 Kubernetes API 类型一致。
    # 副本上下限都是边界条件，最小值不可以大于最大值。
    # 默认的 1 到 4 适合单节点商城演示及重复部署。
    def __post_init__(self):
        for value in (self.min_replicas, self.max_replicas, self.target_cpu):
            # 允许正的任意 CPU 百分比有助于按较低的 request 设置策略。
            # 在提交 spec 前验证副本区间，避免无效 autoscaler 进入集群。
            if type(value) is not int or not 1 <= value <= MAX_INT32:
                raise ClusterError("副本数和 CPU 目标使用率须为正整数，且不能超过 2147483647。", 422)
        if self.min_replicas > self.max_replicas:
            raise ClusterError("最小副本数不能超过最大副本数。", 422)


@dataclass(frozen=True)
# config 始终存在，用于尚未启用时的表单默认值。
# enabled 表示配置存在，它和控制器是否已读到变量是不同状态。
# desired_replicas 是 HPA 建议值，控制器配置刚提交时可能还没有值。
# 条件保留 Kubernetes 提供的 reason 和 message，供诊断面板展开。
# cpu_average_millicores 是当前采样到的平均 Pod 用量。
class HpaStatus:
    config: HpaConfig
    enabled: bool
    state: str
    cpu_utilization: int | None = None
    desired_replicas: int | None = None
    conditions: tuple[client.V2HorizontalPodAutoscalerCondition, ...] = ()
    hint: str | None = None
    cpu_average_millicores: float | None = None


# 指标列表里可能同时存在内存指标和自定义指标。
# 这里明确取 Resource 类型的 CPU 项，以对应利用率伸缩策略。
# spec.metrics 与 status.currentMetrics 都用这一筛选口径。
def cpu_resource(metrics):
    # 指标目标和当前读数是不同的 Kubernetes 数据结构。
    # 它们都封装在带名称及资源类别的列表元素内。
    # 抽取同一个 CPU 项，使显示值与被管理的目标一致。
    return next(
        (metric.resource for metric in metrics or []
         if metric.type == "Resource" and metric.resource and metric.resource.name == "cpu"),
        None,
    )


# CPU request 会参与 HPA 利用率的分母。
# 保留用户明确配置的正值，避免更新 HPA 时改变部署资源规格。
# 补齐的 request 采用平台默认值，并受容器已有 CPU limit 约束。
# Kubernetes Quantity 可能写成整核或毫核，比较时统一解析。
# 输出只包含需要修改的容器及字段，供战略合并补丁使用。
# 容器名称是 Kubernetes 对容器列表进行战略合并时的键。
def missing_cpu_requests(containers) -> list[dict]:
    changes = []
    for container in containers:
        resources = container.resources
        # 将空缺和显式的 CPU 零请求视为同一种待补齐情况。
        # 保留资源对象中已有的内存与其他资源字段。
        # 限制低于平台默认请求时，直接采用限制值以满足 API 约束。
        requests = (resources.requests or {}) if resources else {}
        if parse_quantity(requests.get("cpu", "0")) > 0:
            continue
        limits = (resources.limits or {}) if resources else {}
        limit = limits.get("cpu", "0")
        request = limit if 0 < parse_quantity(limit) < parse_quantity(CPU_REQUEST) else CPU_REQUEST
        changes.append({"name": container.name, "resources": {"requests": {"cpu": request}}})
    return changes


class HpaController:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    # 先核对目标 Deployment 归属，再枚举同命名空间全部 HPA。
    # 已有别名 HPA 指向同一个应用时，应先由操作者确认该对象。
    # 两个伸缩器同时修改同一个 scale 子资源会产生竞争。
    # 发现同名 HPA 时还要确认 API 版本、类型、应用关联和商城标签。
    # 商城标签用于排除旧部署或归属不同的同名对象。
    # 同名检查与已有别名检查共同阻止无意接管外部资源。
    def _current(self, deployment: client.V1Deployment) -> client.V2HorizontalPodAutoscaler | None:
        require_managed(deployment, "Deployment")
        name = deployment.metadata.name
        # 查询全部伸缩器是为了也发现名称不同的竞争对象。
        # 只要竞争对象指向这个 Deployment，操作者就需要先处理它。
        # 同名 HPA 则继续核对其 owner ref 和目标资源类型。
        autoscalers = self.resources.autoscaling.list_namespaced_horizontal_pod_autoscaler(
            self.resources.namespace, _request_timeout=REQUEST_TIMEOUT,
        )
        current = None
        for hpa in autoscalers.items:
            target = hpa.spec.scale_target_ref
            targets_app = target.kind == "Deployment" and target.name == name
            if hpa.metadata.name != name:
                if targets_app:
                    # 发现多个 HPA 的冲突时，错误包含对象名便于定位。
                    # 检查后才能决定创建一份新 HPA，还是补丁修改原来的对象。
                    raise ClusterError(f"应用已由 HPA {hpa.metadata.name} 管理，请先处理该 HPA。", 409)
                continue
            require_managed(hpa, "HPA")
            require_same_deployment(hpa, deployment)
            part_of = (deployment.metadata.labels or {}).get(PART_OF)
            # 同名 HPA 的 target API 必须是 apps/v1 Deployment。
            # 普通应用无需 part-of；带商城标记的 Deployment 要求 HPA 同样标记。
            # 判断结果由配置和状态读取共用，让两条路径的资源归属一致。
            if not targets_app or target.api_version != "apps/v1" or (
                part_of and (hpa.metadata.labels or {}).get(PART_OF) != part_of
            ):
                raise ClusterError(f"同名 HPA {name} 的目标或归属与应用不符。", 409)
            current = hpa
        return current

    # Deployment 主容器和常驻 init 容器都可能贡献 CPU 使用量。
    # restartPolicy 为 Always 的 init 容器按 sidecar 处理。
    # 普通 init 容器会先结束，不作为持续工作的容器补齐请求值。
    # 使用当前资源版本发起补丁可以检测同时发生的 Deployment 更新。
    # 战略合并按容器名称增量更新，保留镜像、端口与其他资源字段。
    # 只有需要填补的列表才放入补丁，避免触发无用滚动更新。
    def _ensure_cpu_requests(self, deployment: client.V1Deployment) -> None:
        # 使用模板容器检查 request，确保后续创建的 Pod 保持配置。
        # 现存 Pod 会由 Deployment 滚动更新，无需单独修改各个 Pod。
        pod = deployment.spec.template.spec
        # 常驻侧车在 initContainers 列表里，补丁按它实际所在列表提交。
        # 主容器与侧车分别计算缺失请求值。
        # 保留任意一类空列表可以避免误写无须调整的模板字段。
        containers = missing_cpu_requests(pod.containers)
        sidecars = missing_cpu_requests(
            container for container in pod.init_containers or []
            if getattr(container, "restart_policy", None) == "Always"
        )
        changes = {}
        if containers:
            changes["containers"] = containers
        if sidecars:
            changes["initContainers"] = sidecars
        # Deployment 的模板改变时 Kubernetes 负责滚动更新。
        # 资源版本检验失败时，应重新读取应用再提交，而非覆盖并行更新。
        # 该补丁在配置 HPA 之前同步提交，使新的模板具备伸缩计算条件。
        if changes:
            self.resources.apps.patch_namespaced_deployment(
                deployment.metadata.name, self.resources.namespace,
                {
                    "metadata": {"resourceVersion": deployment.metadata.resource_version},
                    "spec": {"template": {"spec": changes}},
                },
                _content_type="application/strategic-merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
            )

    # keep_existing 用于商城部署重试，保留已存在的 HPA 参数。
    # 配置过程中先确认被管理的 Deployment，再处理伸缩器。
    # 开启 HPA 可以触发 Deployment 模板改动，表单会提示可能的滚动更新。
    # 利用率目标绑定 Resource CPU，Kubernetes 按 Pod 汇总用量。
    # 更新只写配置字段与资源版本，不替换 Kubernetes 已记录的状态。
    # 使用资源版本允许客户端区分正常更新与并发修改后的冲突。
    # 创建时携带 Deployment owner reference，资源可随父对象回收。
    # 商城归属标签也写到 HPA，便于重试和清理时验证。
    def configure(self, deployment: client.V1Deployment, config: HpaConfig, *, keep_existing=False) -> bool:
        """Create or update the CPU autoscaler. Return True only for a new HPA."""
        current = self._current(deployment)
        if current and keep_existing:
            return False

        self._ensure_cpu_requests(deployment)
        name = deployment.metadata.name
        # 两种写入方案使用相同 spec，创建与更新的 CPU 目标语义保持一致。
        # 最小值、最大值与目标均由已经校验过的表单数据填充。
        # HPA 根据期望规模更新目标 Deployment 的 scale 子资源。
        namespace = self.resources.namespace
        autoscaling = self.resources.autoscaling
        spec = {
            "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": name},
            "minReplicas": config.min_replicas,
            "maxReplicas": config.max_replicas,
            "metrics": [{
                "type": "Resource",
                # CPU 使用率目标记录在 target.averageUtilization。
                # 目标写入 spec，状态由控制器在后续周期填充。
                "resource": {
                    "name": "cpu", "target": {"type": "Utilization", "averageUtilization": config.target_cpu},
                },
            }],
        }
        if current:
            autoscaling.patch_namespaced_horizontal_pod_autoscaler(
                # 更新现有对象时保留其 owner reference 和状态。
                # 现有对象 metadata 的资源版本在本次状态读取后已确定。
                # 返回 False 专指本次未创建，更新与保留对商城均可作为复用结果。
                name, namespace,
                {"metadata": {"resourceVersion": current.metadata.resource_version}, "spec": spec},
                _content_type="application/merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
            )
            return False

        labels = managed_labels(name)
        if part_of := (deployment.metadata.labels or {}).get(PART_OF):
            labels[PART_OF] = part_of
        body = {
            "apiVersion": "autoscaling/v2",
            "kind": "HorizontalPodAutoscaler",
            "metadata": {"name": name, "labels": labels, "ownerReferences": [deployment_owner(deployment)]},
            "spec": spec,
        }
        # 新建冲突可能由另一个商城部署请求先完成。
        # 允许重试复用时重新经过 _current 的所有权验证。
        # 普通配置遇到并行新建失败时将冲突返回给页面。
        try:
            autoscaling.create_namespaced_horizontal_pod_autoscaler(namespace, body, _request_timeout=REQUEST_TIMEOUT)
        except ApiException as error:
            if error.status == 409 and keep_existing and self._current(deployment):
                return False
            raise
        # 这里的成功返回表示 Kubernetes 接受了创建请求。
        # CPU 采样、控制器同步和新 Pod 就绪发生在后续周期。
        return True

    # 始终从当前对象的 spec 读取目标和边界，便于刷新后回显。
    # 未启用和缺少 CPU 利用率目标各有独立提示。
    # 控制器可能刚收到修改，只有它观察到对应 Generation 后才读取本次状态。
    # 能否调整副本由 AbleToScale 描述。
    # 能否得到可用指标由 ScalingActive 描述。
    # ScalingLimited 用于表示建议副本数触及上下界。
    # 等候缩容时使用控制器的原因代码判断稳定窗口。
    # 这些条件的优先级保证指标异常时先反馈异常原因。
    def status(self, deployment: client.V1Deployment) -> HpaStatus:
        hpa = self._current(deployment)
        if not hpa:
            return HpaStatus(HpaConfig(), False, "未启用")

        resource = cpu_resource(hpa.spec.metrics)
        target = resource.target.average_utilization if resource else None
        config = HpaConfig(hpa.spec.min_replicas or 1, hpa.spec.max_replicas, target or HpaConfig().target_cpu)
        status = hpa.status
        if not target:
            return HpaStatus(config, False, "尚未配置 CPU 使用率目标")
        # observedGeneration 描述控制器处理到的资源版本世代。
        # 旧一轮计算只能用来调试，保存后的页面等新一代同步再回显指标。
        # 当控制器还未写入状态时，页面需要保留新参数便于用户确认。
        if not status or (
            status.observed_generation is not None and hpa.metadata.generation is not None
            and status.observed_generation < hpa.metadata.generation
        ):
            return HpaStatus(config, True, "等待控制器同步")

        # 某些 Kubernetes 状态只是短暂的初始化状态。
        # 读取条件按键查找以适应条件顺序的变化。
        # 当数据尚未产生时，保留清晰的等待提示。
        conditions = tuple(status.conditions or [])
        by_type = {condition.type: condition for condition in conditions}
        able = by_type.get("AbleToScale")
        active = by_type.get("ScalingActive")
        limited = by_type.get("ScalingLimited")
        hint = None
        if able and able.status == "False":
            state, hint = "暂未生效", "HPA 暂时无法调整副本数。"
        elif active and active.status == "False":
            state, hint = "暂未生效", "HPA 暂时无法根据 CPU 指标计算副本数。"
        elif not active or active.status != "True":
            state = "等待 CPU 指标"
        elif able and able.status == "True" and able.reason == "ScaleDownStabilized":
            # 缩容稳定期取集群实际配置，因此页面显示状态而不自行倒计时。
            # 建议规模触及上下界时，保留目标设置并解释受限原因。
            # Kubernetes 原始条件在异常时可进一步区分指标和调度问题。
            state, hint = "等待缩容", "HPA 正在等待缩容稳定窗口结束，暂时保留近期建议的副本数。"
        elif limited and limited.status == "True":
            state = {
                "TooManyReplicas": "扩容受副本上限限制",
                "TooFewReplicas": "缩容受副本下限限制",
            }.get(limited.reason, "伸缩受到限制")
        else:
            state = "运行中"
        cpu = cpu_resource(status.current_metrics) if active and active.status == "True" else None
        reading = cpu.current if cpu else None
        # 指标失效时 Kubernetes 可能仍留有上一轮读数。
        # 只呈现控制器确认仍可按 CPU 指标计算时的采样。
        # 比例与实际用量取自同一条 currentMetrics，避免不同采样窗口混用。
        # 将 Quantity 换算为毫核，便于和商城 Pod 的请求量做直接比较。
        # 可用的真实零值需要显示，缺失值才用空缺说明。
        average = reading.average_value if reading else None
        return HpaStatus(
            # 状态对象包含原始条件及中文提示，调用者可按场景展示。
            # 指标可能有真实零值；None 表示当前读数无法取得。
            config, True, state,
            cpu_utilization=reading.average_utilization if reading else None,
            desired_replicas=status.desired_replicas,
            conditions=conditions,
            hint=hint,
            cpu_average_millicores=float(parse_quantity(average) * 1000) if average is not None else None,
        )

    # 通过指标 API 探测连接与权限，状态仍取自 HPA 控制器。
    # 某些 kubeconfig 可读 HPA 却不能列出 Pod 指标。
    # 权限不足需要报告为权限问题，以免被误判为插件故障。
    # 指标端点暂时不可访问时，页面继续显示已经读到的配置和诊断条件。
    def metrics_warning(self) -> str | None:
        try:
            self.resources.metrics.list_namespaced_custom_object(
                "metrics.k8s.io", "v1beta1", self.resources.namespace, "pods", _request_timeout=REQUEST_TIMEOUT,
            )
        except API_ERRORS as error:
            if isinstance(error, ApiException) and error.status in (401, 403):
                return "当前 kubeconfig 无权读取 CPU 指标，请通过 HPA 状态确认伸缩是否生效。"
            return "CPU 指标服务不可用。请检查 Minikube 的 metrics-server 插件和 kubectl top pods。"
        return None
