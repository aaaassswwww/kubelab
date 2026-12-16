"""Read-only status for Prometheus and Grafana in the monitoring namespace.

The monitoring stack is deployed from observability/ manifests and is not
managed by the platform application lifecycle. This module only checks whether
its Deployments and Services exist and are ready.
"""

# 监控组件位于独立命名空间，避免被平台应用列表和清理操作影响。
# 读取只返回普通字典，供监控页面和 JSON 接口共用。
from kubernetes.client.exceptions import ApiException

from app.cluster.resources import REQUEST_TIMEOUT

# 监控清单使用独立命名空间，商城应用仍在 kubelab。
# 这是监控组件的 Kubernetes 状态探查。
# 组件就绪后，用户可打开 Prometheus 检查实际抓取目标。
# 服务名和端口与 Kustomize 目录中的 manifest 保持一致。
# 默认本机转发使用同样端口，脚本也允许更换本机端口。
# 工作负载对应单独的 Deployment，分别读取就绪情况。
MONITORING_NAMESPACE = "monitoring"
# 组件名称与 observability 清单中的 Deployment/Service 名称一致。
COMPONENTS = (
    ("prometheus", "Prometheus", 9090),
    ("grafana", "Grafana", 3000),
)


# 命名空间或组件不存在可以正常展示初始化状态。
# 权限和超时错误由调用入口返回诊断，便于排查 kubeconfig。
def _not_found(error: ApiException) -> bool:
    return error.status == 404


# 控制器与应用管理页共用当前 kubeconfig context。
# 它查询监控命名空间的对象，与商城资源分开。
# 结果用普通字典输出，使 HTML 与 JSON 对状态的解释一致。
class ObservabilityController:
    def __init__(self, resources):
        self.resources = resources

    # 命名空间不存在时无需继续读取 Deployment 和 Service。
    # 权限或连接错误继续抛出，由路由层统一转换为可读提示。
    # 首次打开面板时监控清单可能还未安装。
    # 读取命名空间是共享的前置检查，可避免继续发送无意义的对象查询。
    # 用户稍后部署后刷新页面，即会读取最新对象。
    def _namespace_exists(self) -> bool:
        try:
            self.resources.core.read_namespace(
                MONITORING_NAMESPACE, _request_timeout=REQUEST_TIMEOUT,
            )
            return True
        except ApiException as error:
            if _not_found(error):
                return False
            raise

    # 逐个读取组件 Deployment 与 Service，缺失时保留未部署状态。
    # 就绪数来自 Deployment status，尚未被控制器写入时按 0 处理。
    # 两个组件各自构造一条初始记录。
    # 某个组件安装完成时，另一个仍可处在等待或未部署阶段。
    # 整体摘要与单组件副本状态一起返回。
    def status(self) -> dict:
        namespace_exists = self._namespace_exists()
        components = []
        # 组件显示顺序依照配置表，便于现场对照脚本。
        # 本机或集群端口由约定决定，是否可用取决于实际服务。
        # 页面可以在部署初始阶段展示名称和操作说明。
        for name, title, port in COMPONENTS:
            component = {
                "name": name,
                "title": title,
                "port": port,
                "deployed": False,
                "desired_replicas": 0,
                "ready_replicas": 0,
                "available_replicas": 0,
                "service": None,
            }
            # 命名空间存在时才发起组件读取。
            # 没有命名空间仍提供完整的两行占位状态。
            if namespace_exists:
                self._read_component(component)
            components.append(component)
        return {
            "namespace": MONITORING_NAMESPACE,
            "context": getattr(self.resources, "context", None),
            # 已有任一组件表示监控安装已开始。
            # 整体就绪要求每个组件都已建立且拥有就绪副本。
            # 快照额外保留可用副本，用于区别 Pod 刚过探针与控制器可用。
            "deployed": any(item["deployed"] for item in components),
            "ready": all(
                item["deployed"] and item["ready_replicas"] > 0 for item in components
            ),
            "components": components,
        }

    # Deployment 提供期望数量和实际就绪数据。
    # Service 是从集群内部访问同一组件的地址资源。
    # 安装可能只成功创建了其中一种，因此分别读取。
    def _read_component(self, component: dict) -> None:
        name = component["name"]
        try:
            deployment = self.resources.apps.read_namespaced_deployment(
                name, MONITORING_NAMESPACE, _request_timeout=REQUEST_TIMEOUT,
            )
        except ApiException as error:
            if not _not_found(error):
                raise
        else:
            status = deployment.status
            # 首轮控制器读取尚可能缺少 status。
            # 此时用零表示还没观测到已就绪的 Pod。
            # 期望数仍可由 Deployment spec 提前显示。
            component.update({
                "deployed": True,
                "desired_replicas": deployment.spec.replicas or 0,
                "ready_replicas": (status.ready_replicas or 0) if status else 0,
                "available_replicas": (status.available_replicas or 0) if status else 0,
            })
        try:
            # 组件工作负载就绪后，服务资源仍可能因部署失败而缺失。
            # Service 状态用于识别监控访问链路中的这一层。
            service = self.resources.core.read_namespaced_service(
                name, MONITORING_NAMESPACE, _request_timeout=REQUEST_TIMEOUT,
            )
        except ApiException as error:
            if not _not_found(error):
                raise
        else:
            # 这里只向页面传组件的 Kubernetes Service 名。
            # 实际本机访问地址另外依据环境配置提供。
            component["service"] = service.metadata.name
