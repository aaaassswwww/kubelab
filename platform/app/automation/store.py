# 商城由商品、库存与订单三个独立 HTTP 服务组成。
# 部署入口把预设参数转换为资源，并按服务返回处理结果。
# 商城默认镜像走开发标签，可以通过环境变量指定已导入镜像。
# 每个服务的名字同时用于 Deployment 和 Service，便于根据名称定位。
# Service 域名给集群内调用提供稳定地址，不依赖某个 Pod 的临时 IP。
# 外部访问策略由 Service 注解决定，商品和库存保持集群内调用。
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
    scrape_annotations,
)


# PART_OF 区分商城组件和一般应用。
# 固定服务名使重复提交可以读取同一批资源。
# 容器与 Service 都使用约定的 TCP 端口。
# 订单由平台注入上游地址，单独运行时仍可使用本机开发配置。
STORE_PART = "kubelab-store"
STORE_PORT = 8000
PRODUCT_NAME = "store-product"
INVENTORY_NAME = "store-inventory"


@dataclass(frozen=True)
# 组件配置为不可变对象，部署时据此验证已存在的资源。
# access 默认只允许集群内访问，浏览器入口由组件明确开启。
# 环境变量采用有序的键值对，最终转换成 Kubernetes 容器 env 列表。
# 商品服务携带预设伸缩配置，其他服务正常按一个副本部署。
class StoreComponent:
    name: str
    title: str
    image: str
    access: str = INTERNAL_ACCESS
    env: tuple[tuple[str, str], ...] = ()
    hpa: HpaConfig | None = None


# 每次构造组件读取环境变量，便于部署到不同的镜像仓库。
# 默认镜像名与本地构建脚本的标签保持一致。
# 订单上游 URL 使用同命名空间的 Service 短名称。
# 即使商品扩到多个副本，订单访问的 URL 也不需要改动。
def store_components() -> tuple[StoreComponent, ...]:
    return (
        StoreComponent(
            PRODUCT_NAME, "商品服务", os.getenv("KUBELAB_STORE_PRODUCT_IMAGE", "kubelab/store-product:dev"),
            hpa=HpaConfig(),
        ),
        StoreComponent(
            # 商品和库存之间没有公开端口转发依赖。
            # 订单通过商品查询与库存查询组合下单结果。
            INVENTORY_NAME, "库存服务", os.getenv("KUBELAB_STORE_INVENTORY_IMAGE", "kubelab/store-inventory:dev"),
        ),
        StoreComponent(
            "store-order", "订单服务", os.getenv("KUBELAB_STORE_ORDER_IMAGE", "kubelab/store-order:dev"),
            # 访问策略作为 Service 元数据保存，普通转发入口可以复用。
            # 传给订单的集群 URL 使用短域名，因为各组件共享命名空间。
            access=LOCAL_ACCESS, env=(
                ("PRODUCT_SERVICE_URL", f"http://{PRODUCT_NAME}:{STORE_PORT}"),
                ("INVENTORY_SERVICE_URL", f"http://{INVENTORY_NAME}:{STORE_PORT}"),
            ),
        ),
    )


@dataclass
# resources 记录各步骤与创建结果，页面据此区分新建和保留。
# 就绪数反映处理当时的控制器状态，部署成功后仍可能处于启动阶段。
# 记录出错步骤有助于重试前只处理真正发生冲突的资源。
class StoreResult:
    component: StoreComponent
    resources: list[tuple[str, bool]] = field(default_factory=list)
    ready: int | None = None
    replicas: int | None = None
    error: str | None = None


# 商城重试按资源逐项检查并补齐，减少重复部署时的数据改动。
# 处理某个组件失败时保留其他组件及本次已经创建的资源。
# 即使 Service 创建失败，新的 Deployment 也会留待后续重试。
# 对外保留逐组件结果，避免一个服务失败掩盖其余组件的状态。
class StoreDeployer:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    # 命名空间是三个组件的共同依赖，先统一检查。
    # 命名空间或访问失败时，每个组件都会带上同一原因。
    # 完成命名空间检查后，每个服务的错误在自身部署流程中被处理。
    def deploy(self, components: tuple[StoreComponent, ...]) -> list[StoreResult]:
        # API 超时与找不到命名空间会产生不同提示，仍映射到同一组服务结果。
        # 对已经启动的部分服务，返回结果不执行隐式回滚。
        # 部署顺序与页面列表顺序由组件描述共同决定。
        try:
            self.resources.ensure_namespace()
        except ClusterError as error:
            # 给每个组件附上命名空间错误，可直接对应页面中的三张卡片。
            # API 不可达时用户可以恢复集群后重复提交同一部署。
            return [StoreResult(component, error=str(error)) for component in components]
        except API_ERRORS as error:
            message = str(api_error("准备商城命名空间", error))
            return [StoreResult(component, error=message) for component in components]
        return [self._deploy_component(component) for component in components]

    # 每个组件使用相同的所有权流程，内容由配置对象提供。
    # 标签首先绑定平台与应用名，再标识它是商城组件。
    # step 会随当前操作更新，用于将 API 错误映射到资源名称。
    # Deployment 的选择器与 Pod 模板标签必须一致。
    # 固定初始副本数仅用于创建场景，重试时不会覆盖既有副本。
    # 就绪探针决定 Pod 是否能加入 Service 后端。
    # 默认 CPU request 对应 HPA 指标分母，资源上限控制节点使用量。
    # 存量资源先经过归属校验，新增关联资源沿用同一 Deployment。
    def _deploy_component(self, component: StoreComponent) -> StoreResult:
        result = StoreResult(component)
        labels = {**managed_labels(component.name), PART_OF: STORE_PART}
        # 商品 Pod 只读取自己的元数据，镜像可复用于任意副本。
        # 使用 fieldRef 让新副本获得真实的 Pod 名称。
        # 默认订单和库存环境变量保持原有服务发现配置。
        # 商城重试仍保留旧部署，更新镜像和模板可通过清理后重新部署。
        environment = [{"name": name, "value": value} for name, value in component.env]
        if component.name == PRODUCT_NAME:
            environment.append({
                "name": "KUBELAB_POD_NAME",
                "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
            })
        step = "Deployment"
        try:
            deployment, created = self.resources.ensure_deployment({
                # 同名 Deployment 的复用由资源层检查平台标签。
                # 如果没有对象才创建带相同预期选择器的模板。
                # 读回资源规格后，还要确认 API 返回值符合当前商城约定。
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": component.name, "labels": labels},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": labels},
                    # Pod 名称由 Kubernetes 生成，商城根据标签连接它们。
                    # 三种服务的实际镜像各自从配置对象读取。
                    # 订单在启动时就能通过容器环境取得商品和库存 Service 的 URL。
                    # 同一容器端口名用于探针和端口列表。
                    "template": {
                        # 商城 Pod 暴露 /metrics，模板注解供 Prometheus 发现。
                        "metadata": {"labels": labels, "annotations": scrape_annotations(STORE_PORT)},
                        "spec": {"containers": [{
                            "name": "http",
                            "image": component.image,
                            "imagePullPolicy": "IfNotPresent",
                            "ports": [{"name": "http", "containerPort": STORE_PORT}],
                            "env": environment,
                            # 请求量用于节点调度和 HPA 的利用率计算。
                            # 上限限制单容器对演示节点的 CPU 和内存占用。
                            # HTTP 健康端点准备好后，该 Pod 才会成为 Service 后端。
                            # 健康端点是三个服务镜像及部署说明共同维护的接口约定。
                            "resources": {
                                "requests": {"cpu": CPU_REQUEST, "memory": "64Mi"},
                                "limits": {"cpu": "500m", "memory": "128Mi"},
                            },
                            "readinessProbe": {"httpGet": {"path": "/healthz", "port": "http"}},
                        }]},
                    },
                },
            })
            # 刚创建的 Deployment 也按商城约定检查选择器。
            # 带额外 matchExpressions 的同名 Deployment 可能选择另一批 Pod。
            # 拒绝接着创建 Service 可以避免把商城流量引向错误的工作负载。
            # 结果记录的是集群状态的快照，部署提交本身不会等待全部就绪。
            selector = deployment.spec.selector
            if selector.match_labels != labels or selector.match_expressions:
                raise ClusterError("同名 Deployment 的 Pod 选择器与商城配置不符。", 409)
            result.resources.append((step, created))
            result.ready = (deployment.status.ready_replicas or 0) if deployment.status else 0
            result.replicas = deployment.spec.replicas

            # ClusterIP 通过标签选择匹配的 Pod，提供集群内通信和流量分发。
            # Service 的 owner reference 连到实际创建或复用的 Deployment。
            # 浏览器端口转发入口也会读取该 Service 的访问注解。
            # 读取到已存在的 Service 时需要核对端口、协议和选择器。
            # 目标端口及类型一致才认为是本次部署可以安全复用的对象。
            # 使用 UID 可以识别先前已被重建的同名 Deployment。
            step = "Service"
            # 步骤发生切换后，Service 冲突不改变本轮已完成的 Deployment 记录。
            # 本机访问和 Kubernetes 服务发现都使用该资源的稳定名称。
            service, created = self.resources.ensure_service({
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {
                    "name": component.name, "labels": labels,
                    "annotations": {ACCESS_ANNOTATION: component.access},
                    "ownerReferences": [deployment_owner(deployment)],
                # 按标签匹配的 Pod 会随扩缩容自动加入或退出服务后端。
                # 订单公开入口通过本机转发连接订单 Service，集群内访问地址保持稳定。
                # Service 端口和目标端口都与模块的 STORE_PORT 配置一致。
                },
                "spec": {
                    "type": "ClusterIP",
                    "selector": labels,
                    "ports": [{"name": "http", "port": STORE_PORT, "targetPort": STORE_PORT}],
                },
            })
            require_same_deployment(service, deployment)
            # 即使同名 Service 通过所有权检查，还须验证访问方式与网络配置。
            # 仅有一个端口可以避免浏览器入口和集群调用在升级前后歧义。
            # 容器默认 TCP 以及显式声明 TCP 使用同一验证规则。
            # 没通过检查的服务不会执行后续的商品 HPA 配置。
            ports = service.spec.ports or []
            if (
                service.spec.type != "ClusterIP" or service.spec.selector != labels
                or (service.metadata.annotations or {}).get(ACCESS_ANNOTATION) != component.access
                or len(ports) != 1 or ports[0].port != STORE_PORT or ports[0].target_port != STORE_PORT
                or ports[0].protocol not in (None, "TCP")
            ):
                raise ClusterError("同名 Service 的访问配置与商城配置不符。", 409)
            result.resources.append((step, created))

            # 先确保 Deployment 和 Service 成功，再进入商品 HPA 步骤。
            # keep_existing 允许操作者先在页面调参，再重试商城部署。
            # HPA 失败时仍保留前两类资源，下次重试从已有对象继续。
            # 错误输出包括步骤名称，以便区分依赖缺失与伸缩配置问题。
            if component.hpa:
                step = "HPA"
                created = HpaController(self.resources).configure(deployment, component.hpa, keep_existing=True)
                result.resources.append((step, created))
        # 业务冲突与 Kubernetes API 请求失败都带上当前步骤。
        # 保留 result 对象使失败卡片可以显示本轮在出错之前的进度。
        # 同一个组件下次重试时，用最新读取结果更新显示。
        except ClusterError as error:
            result.error = f"{step}：{error}"
        except API_ERRORS as error:
            result.error = str(api_error(step, error))
        return result
