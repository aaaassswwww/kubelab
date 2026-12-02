from dataclasses import dataclass, field
import os

from app.automation.hpa import HpaConfig, HpaController
from app.cluster.resources import (
    ACCESS_ANNOTATION,
    API_ERRORS,
    CPU_REQUEST,
    INTERNAL_ACCESS,
    LOCAL_ACCESS,
    PART_OF,
    ClusterError,
    ManagedResources,
    api_error,
    deployment_owner,
    managed_labels,
    require_same_deployment,
)


STORE_PART = "kubelab-store"
STORE_PORT = 8000
PRODUCT_NAME = "store-product"
INVENTORY_NAME = "store-inventory"


@dataclass(frozen=True)
class StoreComponent:
    name: str
    title: str
    image: str
    access: str = INTERNAL_ACCESS
    env: tuple[tuple[str, str], ...] = ()
    hpa: HpaConfig | None = None


def store_components() -> tuple[StoreComponent, ...]:
    return (
        StoreComponent(
            PRODUCT_NAME, "商品服务", os.getenv("KUBELAB_STORE_PRODUCT_IMAGE", "kubelab/store-product:dev"),
            hpa=HpaConfig(),
        ),
        StoreComponent(
            INVENTORY_NAME, "库存服务", os.getenv("KUBELAB_STORE_INVENTORY_IMAGE", "kubelab/store-inventory:dev"),
        ),
        StoreComponent(
            "store-order", "订单服务", os.getenv("KUBELAB_STORE_ORDER_IMAGE", "kubelab/store-order:dev"),
            access=LOCAL_ACCESS, env=(
                ("PRODUCT_SERVICE_URL", f"http://{PRODUCT_NAME}:{STORE_PORT}"),
                ("INVENTORY_SERVICE_URL", f"http://{INVENTORY_NAME}:{STORE_PORT}"),
            ),
        ),
    )


@dataclass
class StoreResult:
    component: StoreComponent
    resources: list[tuple[str, bool]] = field(default_factory=list)
    ready: int | None = None
    replicas: int | None = None
    error: str | None = None


class StoreDeployer:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    def deploy(self, components: tuple[StoreComponent, ...]) -> list[StoreResult]:
        try:
            self.resources.ensure_namespace()
        except ClusterError as error:
            return [StoreResult(component, error=str(error)) for component in components]
        except API_ERRORS as error:
            message = str(api_error("准备商城命名空间", error))
            return [StoreResult(component, error=message) for component in components]
        return [self._deploy_component(component) for component in components]

    def _deploy_component(self, component: StoreComponent) -> StoreResult:
        result = StoreResult(component)
        labels = {**managed_labels(component.name), PART_OF: STORE_PART}
        step = "Deployment"
        try:
            deployment, created = self.resources.ensure_deployment({
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": component.name, "labels": labels},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": labels},
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {"containers": [{
                            "name": "http",
                            "image": component.image,
                            "imagePullPolicy": "IfNotPresent",
                            "ports": [{"name": "http", "containerPort": STORE_PORT}],
                            "env": [{"name": name, "value": value} for name, value in component.env],
                            "resources": {
                                "requests": {"cpu": CPU_REQUEST, "memory": "64Mi"},
                                "limits": {"cpu": "500m", "memory": "128Mi"},
                            },
                            "readinessProbe": {"httpGet": {"path": "/healthz", "port": "http"}},
                        }]},
                    },
                },
            })
            selector = deployment.spec.selector
            if selector.match_labels != labels or selector.match_expressions:
                raise ClusterError("同名 Deployment 的 Pod 选择器与商城配置不符。", 409)
            result.resources.append((step, created))
            result.ready = (deployment.status.ready_replicas or 0) if deployment.status else 0
            result.replicas = deployment.spec.replicas

            step = "Service"
            service, created = self.resources.ensure_service({
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {
                    "name": component.name, "labels": labels,
                    "annotations": {ACCESS_ANNOTATION: component.access},
                    "ownerReferences": [deployment_owner(deployment)],
                },
                "spec": {
                    "type": "ClusterIP",
                    "selector": labels,
                    "ports": [{"name": "http", "port": STORE_PORT, "targetPort": STORE_PORT}],
                },
            })
            require_same_deployment(service, deployment)
            ports = service.spec.ports or []
            if (
                service.spec.type != "ClusterIP" or service.spec.selector != labels
                or (service.metadata.annotations or {}).get(ACCESS_ANNOTATION) != component.access
                or len(ports) != 1 or ports[0].port != STORE_PORT or ports[0].target_port != STORE_PORT
                or ports[0].protocol not in (None, "TCP")
            ):
                raise ClusterError("同名 Service 的访问配置与商城配置不符。", 409)
            result.resources.append((step, created))

            if component.hpa:
                step = "HPA"
                created = HpaController(self.resources).configure(deployment, component.hpa, keep_existing=True)
                result.resources.append((step, created))
        except ClusterError as error:
            result.error = f"{step}：{error}"
        except API_ERRORS as error:
            result.error = str(api_error(step, error))
        return result
