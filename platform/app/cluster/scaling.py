# 手动副本伸缩只调整 Deployment 的期望副本数。
# 与 HPA 互斥：存在指向该 Deployment 的 HPA 时拒绝写入，避免被控制器覆盖。
# 补丁携带 resourceVersion，防止覆盖并行发生的配置修改。
# Service、镜像、资源规格、环境和发布策略均不在补丁内，因此保持不变。
from dataclasses import dataclass

from app.cluster.resources import (
    REQUEST_TIMEOUT,
    ClusterError,
    ManagedResources,
    require_managed,
)


# 副本数采用 Kubernetes Deployment spec.replicas 的有符号 32 位整数范围。
MAX_REPLICAS = 2_147_483_647


@dataclass(frozen=True)
# desired 来自 Deployment spec，缺失时按 Kubernetes 默认值 1 处理。
# current、ready 和 available 来自 Deployment status，用于页面展示。
# hpa_name 非空表示副本由 HPA 控制，接口将拒绝手动伸缩。
# hint 提供页面可直接展示的冲突说明。
class ScaleStatus:
    desired_replicas: int
    current_replicas: int
    ready_replicas: int
    available_replicas: int
    hpa_name: str | None = None
    hint: str | None = None


# 手动入口将伸缩动作限定为目标 Deployment 的副本字段。
# 控制器负责把 spec 的期望数量转化为 Pod 的增减。
# 当前、就绪和可用数量可在页面上随集群进度更新。
class ScaleController:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    # 任意名称的 HPA 只要目标指向当前 Deployment 都会接管副本数。
    # 因此列出命名空间中的 HPA 并按 scaleTargetRef 判断，而不只看同名对象。
    # 返回名称用于错误信息和页面提示；读取失败交给调用方处理。
    def _hpa_name(self, deployment) -> str | None:
        # HPA 可以使用不同名称，但仍会写入同一个 Deployment 的规模子资源。
        # 如集群无法返回列表，调用方需要报告失败并让用户重新检查。
        autoscalers = self.resources.autoscaling.list_namespaced_horizontal_pod_autoscaler(
            self.resources.namespace, _request_timeout=REQUEST_TIMEOUT,
        )
        # 空 HPA 集合代表当前可以考虑由用户设定副本。
        # 无法解析目标的 HPA 无法明确关联到本次应用。
        for hpa in getattr(autoscalers, "items", None) or []:
            spec = getattr(hpa, "spec", None)
            target = getattr(spec, "scale_target_ref", None) if spec else None
            if target and target.kind == "Deployment" and target.name == deployment.metadata.name:
                return hpa.metadata.name or deployment.metadata.name
        return None

    @staticmethod
    # Kubernetes 未设置 spec.replicas 时默认期望 1 个副本。
    # 比较相同副本数和展示状态使用同一口径。
    # 显式值来自 Deployment 对象的期望字段，与状态副本不同。
    # 保留 API 返回的零值便于显示集群外部调整后的当前配置。
    def _desired_replicas(deployment) -> int:
        replicas = deployment.spec.replicas if deployment.spec else None
        return replicas if replicas is not None else 1

    # 读取状态前同样校验资源归属，避免展示外部同名 Deployment 的信息。
    # 检测 HPA 时返回可读提示，页面据此隐藏提交表单。
    # 此入口只读，详情面板可与 HPA 状态独立显示。
    # 暂无控制器快照时，实际副本用零表示尚未观测到实例。
    def status(self, deployment) -> ScaleStatus:
        require_managed(deployment, "Deployment")
        hpa_name = self._hpa_name(deployment)
        status = deployment.status
        return ScaleStatus(
            desired_replicas=self._desired_replicas(deployment),
            current_replicas=(status.replicas or 0) if status else 0,
            ready_replicas=(status.ready_replicas or 0) if status else 0,
            available_replicas=(status.available_replicas or 0) if status else 0,
            hpa_name=hpa_name,
            hint=f"应用由 HPA {hpa_name} 管理副本数，暂不能手动伸缩。" if hpa_name else None,
        )

    # 只补丁 Deployment 的期望副本数，由 Deployment 控制器处理 Pod 创建或回收。
    # 先校验参数与 HPA 冲突，再检查是否与当前副本数相同，避免无意义写入。
    # 拒绝布尔值，Python 中 bool 是 int 的子类，不能当作副本数。
    # 页面可提前禁用写入，但提交时仍要重新核对运行时状态。
    # API 的资源版本可防止从旧页面覆盖后来发生的 Deployment 修改。
    def scale(self, deployment, replicas: int) -> None:
        require_managed(deployment, "Deployment")
        if type(replicas) is not int or not 1 <= replicas <= MAX_REPLICAS:
            raise ClusterError("副本数须为正整数，且不能超过 2147483647。", 422)
        hpa_name = self._hpa_name(deployment)
        if hpa_name:
            raise ClusterError(f"应用由 HPA {hpa_name} 管理副本数，请先移除 HPA 再手动伸缩。", 409)
        if replicas == self._desired_replicas(deployment):
            raise ClusterError(f"期望副本数已是 {replicas}。", 422)
        # 使用最新读取到的对象构造最小补丁。
        # 副本更新被接受后，调度和就绪需要由控制器异步完成。
        self.resources.apps.patch_namespaced_deployment(
            deployment.metadata.name, self.resources.namespace,
            {
                "metadata": {"resourceVersion": deployment.metadata.resource_version},
                "spec": {"replicas": replicas},
            },
            _content_type="application/strategic-merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
        )
