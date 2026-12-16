"""Read-only status for Prometheus and Grafana in the monitoring namespace.

The monitoring stack is deployed from observability/ manifests and is not
managed by the platform application lifecycle. This module only checks whether
its Deployments and Services exist and are ready.
"""

# 监控组件位于独立命名空间，避免被平台应用列表和清理操作影响。
# 读取只返回普通字典，供监控页面和 JSON 接口共用。
from kubernetes.client.exceptions import ApiException

from app.cluster.resources import REQUEST_TIMEOUT

MONITORING_NAMESPACE = "monitoring"
# 组件名称与 observability 清单中的 Deployment/Service 名称一致。
COMPONENTS = (
    ("prometheus", "Prometheus", 9090),
    ("grafana", "Grafana", 3000),
)


def _not_found(error: ApiException) -> bool:
    return error.status == 404


class ObservabilityController:
    def __init__(self, resources):
        self.resources = resources

    # 命名空间不存在时无需继续读取 Deployment 和 Service。
    # 权限或连接错误继续抛出，由路由层统一转换为可读提示。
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
    def status(self) -> dict:
        namespace_exists = self._namespace_exists()
        components = []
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
            if namespace_exists:
                self._read_component(component)
            components.append(component)
        return {
            "namespace": MONITORING_NAMESPACE,
            "context": getattr(self.resources, "context", None),
            "deployed": any(item["deployed"] for item in components),
            "ready": all(
                item["deployed"] and item["ready_replicas"] > 0 for item in components
            ),
            "components": components,
        }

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
            component.update({
                "deployed": True,
                "desired_replicas": deployment.spec.replicas or 0,
                "ready_replicas": (status.ready_replicas or 0) if status else 0,
                "available_replicas": (status.available_replicas or 0) if status else 0,
            })
        try:
            service = self.resources.core.read_namespaced_service(
                name, MONITORING_NAMESPACE, _request_timeout=REQUEST_TIMEOUT,
            )
        except ApiException as error:
            if not _not_found(error):
                raise
        else:
            component["service"] = service.metadata.name
