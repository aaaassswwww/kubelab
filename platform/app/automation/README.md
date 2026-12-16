# 自动化流程 组员 3

## 本地联调

安装 Python 3.12、Minikube，以及 PATH 中可运行的 `kubectl`。在仓库根目录执行以下命令。镜像名称、容器端口和订单服务环境变量见[商城部署约定](../../../docs/interfaces.md#商城部署约定)。

```sh
minikube start
minikube addons enable metrics-server
minikube image build -t kubelab/store-product:dev examples/store/product
minikube image build -t kubelab/store-inventory:dev examples/store/inventory
minikube image build -t kubelab/store-order:dev examples/store/order
```

平台默认读取 kubeconfig 的 `minikube` 上下文。使用自定义 Minikube profile 时，启动平台前将 `KUBELAB_KUBE_CONTEXT` 设为对应上下文名称。可用 `KUBELAB_STORE_PRODUCT_IMAGE`、`KUBELAB_STORE_INVENTORY_IMAGE` 和 `KUBELAB_STORE_ORDER_IMAGE` 指定其他已导入的镜像标签。按[项目说明](../../../README.md#本地运行平台)启动平台后，从首页进入「商城示例」，点击「一键部署商城」。

- 每个服务分别显示 Deployment 和 Service 的创建结果。商品服务另有 HPA 结果。Pod 就绪后，可从商城页面或「应用管理」中的订单服务详情打开订单服务。当前服务镜像均可用 `/healthz` 验证 HTTP 连通性。
- 「重试部署」会保留已创建的资源及 HPA 参数，并继续创建缺失项。商城使用固定的三组资源名称。同名资源归属冲突时，先核对冲突项再重试。更新镜像时，可在应用清理后重新部署。
- 「应用管理」列出普通应用及商城应用。在应用详情中点击「配置 HPA」，即可启用、修改或刷新状态。启用 HPA 时，平台会为缺少有效 CPU request 的容器补齐请求值。
- 商城每个容器请求 `100m` CPU 和 `64Mi` 内存，上限为 `500m` CPU 和 `128Mi` 内存。商品 HPA 默认 `1–4` 个副本，CPU 目标为 `50%`。运行负载时，在 HPA 页面刷新状态，查看实际 CPU 使用率和当前、就绪、期望副本数。

出现 `CPU 指标服务不可用` 提示时，确认 metrics-server 插件已启用。新 Pod 启动后，等待 `kubectl --context minikube -n kubelab top pods` 返回指标，再刷新页面。若 Pod 一直未就绪，可用 `kubectl --context minikube -n kubelab get pods` 查看状态，镜像拉取错误时核对镜像标签和 Minikube 中已导入的镜像。

## 平台模块接入

- Deployment 与 Service 使用 `kubelab` 命名空间和 `app.kubernetes.io/managed-by=kubelab` 标签。Service 与 Deployment 同名，且 Service 选择器包含 Deployment 的 `matchLabels` 并匹配 Pod 模板标签。关联资源可通过应用名和归属标签查找。商城的 Service 与模块创建的 HPA 也引用各自的 Deployment，集群可随之回收关联资源。
- Service 的 `kubelab.io/access` 注解支持 `local` 和 `internal`。省略注解时默认提供本机访问。`local` 服务须配置单个 TCP 端口，访问入口在 Pod 就绪后通过 `kubectl port-forward` 绑定 `127.0.0.1`。转发终止时可再点入口重连，平台退出时会结束转发进程。
- 页面可用 `request.url_for("automation_hpa", name=应用名)` 和 `request.url_for("automation_open_app", name=应用名)` 复用应用入口。商城入口路由名为 `automation_store`。资源读取、归属判断和连接在 `app.cluster.resources` 中，CPU HPA 和商城部署流程在 `app.automation` 中。

商城 Deployment 的 Pod 模板带有 `prometheus.io/scrape=true`、`prometheus.io/port=8000`、`prometheus.io/path=/metrics` 抓取注解，三个服务均暴露 `/metrics`。升级前已存在的商城 Deployment 在重试部署时不会覆盖模板，需要先清理后重新部署才能被 Prometheus 自动发现。监控组件部署与 Grafana 看板见[可观测性设计](../../../docs/observability.md)。

在安装了平台依赖的环境中，从 `platform/` 执行 `python -m unittest discover -s tests -v` 运行模块的回归测试。
