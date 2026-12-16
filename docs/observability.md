# 可观测性（Prometheus 指标与 Grafana 看板）功能说明与设计计划

## 1. 背景与现状

平台已经支持集群与应用概览、部署与清理、CPU HPA、商城一键部署、应用访问入口、滚动更新与版本回滚、手动副本伸缩和滚动发布策略配置。集群中启用的 Metrics Server 只向 Kubernetes 聚合 API 提供 Pod 的 CPU/内存瞬时读数，用于 HPA 计算和页面展示，不具备历史存储、按标签聚合、请求延迟统计或可视化看板能力。

商城三个微服务目前只提供业务接口和 `/healthz`。平台无法观察各服务的请求速率、错误率、延迟分布、在途请求数、下单结果和流量在各 Pod 之间的分布，也不便于演示微服务可观测性的完整链路。

本次扩展为商城微服务加入 Prometheus 指标，并为本地 Minikube 环境提供 Prometheus 抓取、Grafana 数据源与看板、部署脚本和平台中的监控入口，形成「指标暴露 → 抓取存储 → 查询展示 → 平台导航」的闭环。

## 2. 扩展目标与范围

### 2.1 本次实现

1. **微服务指标暴露**：商品、库存、订单三个服务均新增 `GET /metrics` 端点，按 Prometheus exposition 格式输出指标；三个镜像的 `requirements.txt` 增加 `prometheus-client`。
2. **HTTP 通用指标**：通过中间件记录所有业务请求的请求总数、请求耗时直方图和当前在途请求数，标签包含服务名、HTTP 方法、路由模板和状态码。
3. **业务指标**：
   - 商品服务记录各商品详情查询成功次数。
   - 库存服务记录各商品库存查询次数及结果（找到 / 未找到）。
   - 订单服务记录下单请求结果分类，以及订单服务调用商品、库存上游服务的次数与耗时。
4. **平台抓取注解**：平台创建普通应用商城应用时，在 Pod 模板上写入标准 `prometheus.io/scrape`、`prometheus.io/port`、`prometheus.io/path` 注解，使 Prometheus 通过 Kubernetes 服务发现自动抓取。
5. **Prometheus 与 Grafana 部署清单**：在独立的 `monitoring` 命名空间中提供命名空间、RBAC、Prometheus 配置与 Deployment/Service、Grafana 配置与 Deployment/Service，以及 Kustomize 入口。
6. **Grafana 看板**：制作 `KubeLab 商城可观测性总览` 看板，覆盖总请求速率、5xx 错误率、P95 延迟、在途请求、采集目标状态、按服务/按 Pod 请求速率、延迟分位数、状态码分布、订单结果、商品查询、库存查询和上游依赖调用等面板。
7. **本地启动与访问脚本**：新增 `scripts/start-observability.py` 用于部署监控组件并建立 Grafana/Prometheus 本机端口转发；`scripts/start-local.py` 在本地一键启动流程中自动部署监控清单，并提供跳过开关。
8. **平台监控页面**：新增 `/observability` 页面，展示 Prometheus、Grafana 在集群中的部署与就绪状态，以及本机看板入口和访问说明。

### 2.2 不在本次范围

- 节点级监控（node-exporter）、容器资源历史（cAdvisor）和 Kubernetes 对象状态指标（kube-state-metrics）。
- 告警规则、Alertmanager、通知渠道和 SLO 管理。
- Prometheus 远程存储或持久化卷；本次使用本地 `emptyDir`，适合本地实验环境。
- Grafana 用户体系、SSO 与对外暴露；本次仅通过本机端口转发访问。
- 日志聚合、分布式链路追踪和 OpenTelemetry 接入。
- 为任意非 Python 用户应用自动注入指标 SDK；平台只提供抓取注解，是否暴露 `/metrics` 由应用镜像决定。

## 3. 设计原则

1. **采用标准生态约定**：使用 Prometheus 官方客户端库、标准 exposition 格式和社区通用的 `prometheus.io/*` Pod 注解。
2. **控制标签基数**：HTTP 指标的 `route` 标签使用 FastAPI 路由模板（如 `/api/products/{product_id}`），而不是原始请求路径；未匹配路由统一记为 `unmatched`；未知商品标识在业务指标中归类为 `unknown`。
3. **低开销与可测性**：中间件只做计数、直方图观测和在途数增减；跳过 `/metrics` 自身请求，避免抓取行为污染业务指标；异常请求按状态码 `500` 记录后继续抛出。
4. **监控资源隔离**：Prometheus 和 Grafana 放在 `monitoring` 命名空间，不添加平台管理标签 `app.kubernetes.io/managed-by=kubelab`，不会被平台的「应用管理」列表和批量清理误删除。
5. **配置即代码**：Prometheus 抓取配置、Grafana 数据源/看板 provider 与看板 JSON 均保存在仓库中，通过 Kustomize ConfigMap 生成器挂载，更新配置后重新应用即可自动滚动生效。
6. **页面状态独立降级**：平台监控页面只读取监控组件状态；组件尚未部署或读取失败时显示说明与访问指引，不影响平台其他页面。
7. **本地环境零依赖**：不依赖 Helm、Prometheus Operator 或持久化卷，只需 `kubectl` 即可部署；Grafana 开启匿名只读访问，同时保留本地管理员账号。

## 4. 模块与数据设计

### 4.1 微服务指标模块 `examples/store/<service>/app/metrics.py`

三个服务各自维护一份独立的 `app/metrics.py`（三个 Dockerfile 均以各自服务目录为构建上下文，不共享 Python 包），内容保持一致，对外提供：

| 函数 | 说明 |
| --- | --- |
| `setup_metrics(app, service)` | 注册 HTTP 中间件，为当前服务实例化指标 |
| `metrics_response()` | 返回 Prometheus 文本格式（`text/plain`）的指标响应，用于 `/metrics` 路由 |

指标定义：

| 指标名 | 类型 | 标签 | 说明 |
| --- | --- | --- | --- |
| `kubelab_http_requests_total` | Counter | `service`、`method`、`route`、`status` | HTTP 请求总数 |
| `kubelab_http_request_duration_seconds` | Histogram | `service`、`method`、`route` | HTTP 请求耗时（秒） |
| `kubelab_http_requests_in_flight` | Gauge | `service` | 当前正在处理的 HTTP 请求数 |

- `service` 取值与商城 Deployment 同名：`store-product`、`store-inventory`、`store-order`。
- 耗时直方图使用适合秒级 HTTP 请求的固定桶：`0.005`、`0.01`、`0.025`、`0.05`、`0.1`、`0.25`、`0.5`、`1`、`2.5`、`5`、`10`。
- 中间件在调用下游前增加 `in_flight`，结束后在 `finally` 中扣减并记录耗时与状态码；处理过程中的未捕获异常按 `500` 记录。
- 路由标签优先读取 `request.scope["route"].path`；404 等未匹配请求记为 `unmatched`。
- 各服务在 `app/main.py` 中调用 `setup_metrics(app, "<服务名>")` 并注册：

```python
@app.get("/metrics", include_in_schema=False)
def metrics():
    return metrics_response()
```

业务与依赖指标：

| 服务 | 指标名 | 类型 | 标签 | 说明 |
| --- | --- | --- | --- | --- |
| 商品 | `kubelab_product_views_total` | Counter | `product_id` | 商品详情查询成功次数 |
| 库存 | `kubelab_inventory_queries_total` | Counter | `product_id`、`result` | 库存查询次数，`result` 为 `found` 或 `not_found` |
| 订单 | `kubelab_order_requests_total` | Counter | `outcome` | 下单请求结果：`success`、`invalid`、`not_found`、`insufficient_stock`、`upstream_error`、`error` |
| 订单 | `kubelab_order_upstream_requests_total` | Counter | `target`、`outcome` | 订单调用上游服务次数，`target` 为 `product` 或 `inventory`，`outcome` 为 HTTP 状态码或 `error` |
| 订单 | `kubelab_order_upstream_request_duration_seconds` | Histogram | `target` | 订单调用上游服务耗时（秒） |

- 订单上游指标在 `_get_json` 内部记录，不改变调用方函数签名，现有测试通过替换 `_get_json` 仍可工作。
- 订单请求结果在 `_create_order` 统一记录，页面下单与 JSON 下单共用同一统计口径。

### 4.2 平台抓取注解

在 `platform/app/cluster/resources.py` 中新增：

| 常量/函数 | 说明 |
| --- | --- |
| `SCRAPE_ANNOTATION = "prometheus.io/scrape"` | 是否允许抓取 |
| `SCRAPE_PORT_ANNOTATION = "prometheus.io/port"` | 抓取端口 |
| `SCRAPE_PATH_ANNOTATION = "prometheus.io/path"` | 抓取路径 |
| `METRICS_PATH = "/metrics"` | 默认指标路径 |
| `scrape_annotations(port)` | 返回三个注解组成的字典 |

- `ClusterOperations.create_app()` 在 Deployment 的 `spec.template.metadata.annotations` 写入注解，端口取用户填写的容器端口。
- `StoreDeployer._deploy_component()` 在商城 Deployment 的 Pod 模板写入相同注解，端口为 `8000`。
- 已存在的 Deployment 在商城「重试部署」时保持原有模板不变，因此升级前已部署的商城 Pod 需要先清理再重新一键部署（或重建 Pod），新注解才会生效；该限制写入操作说明。

### 4.3 监控清单目录 `observability/`

```text
observability/
├── kustomization.yaml
├── manifests/
│   ├── namespace.yaml
│   ├── rbac.yaml
│   ├── prometheus.yaml
│   └── grafana.yaml
├── config/
│   ├── prometheus.yml
│   ├── grafana-datasources.yml
│   └── grafana-dashboards.yml
└── dashboards/
    └── kubelab-overview.json
```

Kustomize 配置：

- `namespace: monitoring` 统一应用到命名空间级资源。
- `configMapGenerator` 从 `config/` 和 `dashboards/` 生成 `prometheus-config`、`grafana-provisioning`、`grafana-dashboards` 三个 ConfigMap，文件内容变更时名称哈希随之变化并触发对应 Deployment 滚动更新。

Prometheus：

- ServiceAccount `prometheus`，ClusterRole 仅授予 `pods` 的 `get`、`list`、`watch` 权限，用于 Kubernetes Pod 服务发现。
- 抓取配置 `config/prometheus.yml`：
  - 全局 `scrape_interval: 15s`、`evaluation_interval: 15s`。
  - Job `kubelab-apps` 使用 `kubernetes_sd_configs` 的 `pod` 角色，限定 `kubelab` 命名空间；仅保留 `Running` 且带 `prometheus.io/scrape=true` 注解的 Pod；根据 `prometheus.io/port` 与 `prometheus.io/path` 重写抓取目标；补充 `namespace`、`pod`、`node`、`app`、`part_of` 标签。
  - Job `prometheus` 抓取自身 `localhost:9090`。
- Deployment 使用 `prom/prometheus:v2.55.1`，数据目录 `/prometheus` 挂载 `emptyDir`，保留 24 小时数据，资源请求 `100m CPU / 128Mi`、上限 `500m CPU / 512Mi`。
- Service `prometheus` 暴露 `9090/TCP`。

Grafana：

- Deployment 使用 `grafana/grafana:11.4.0`，资源请求 `100m CPU / 128Mi`、上限 `500m CPU / 512Mi`。
- 环境变量开启匿名只读：`GF_AUTH_ANONYMOUS_ENABLED=true`、`GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer`，并设置本地管理员 `admin/admin`；默认首页指向预置 JSON 看板。
- Provisioning 挂载 `/etc/grafana/provisioning`：
  - 数据源 `Prometheus`，固定 UID `kubelab-prometheus`，类型 `prometheus`，地址 `http://prometheus:9090`，设为默认数据源。
  - 看板 provider 指向 `/var/lib/grafana/dashboards`，文件夹为 `KubeLab`。
- Service `grafana` 暴露 `3000/TCP`。

### 4.4 Grafana 看板 `kubelab-overview.json`

看板 UID 为 `kubelab-store-overview`，标题为「KubeLab 商城可观测性总览」，默认时间范围最近 15 分钟，10 秒自动刷新，全部面板使用数据源 UID `kubelab-prometheus`。

| 行 | 面板 | 类型 | PromQL 概要 |
| --- | --- | --- | --- |
| 概览 | 总请求速率 | Stat | `sum(rate(kubelab_http_requests_total[1m]))` |
| 概览 | 5xx 错误率 | Stat | 5xx 速率 / 总速率 |
| 概览 | P95 请求延迟 | Stat | `histogram_quantile(0.95, ...)` |
| 概览 | 当前在途请求 | Stat | `sum(kubelab_http_requests_in_flight)` |
| 概览 | 在线采集目标 | Stat | `count(up{job="kubelab-apps"} == 1)` |
| 概览 | 订单成功总数 | Stat | `sum(kubelab_order_requests_total{outcome="success"})` |
| 流量 | 各服务请求速率 | Time series | `sum by (service) (rate(kubelab_http_requests_total[1m]))` |
| 流量 | 各服务状态码分布 | Time series（堆叠） | `sum by (service, status) (rate(...[1m]))` |
| 性能 | 各服务延迟分位数 P95/P99 | Time series | 按 `service` 分组的 `histogram_quantile` |
| 负载 | 各 Pod 请求速率 | Time series | `sum by (pod, service) (rate(...[1m]))`，用于观察多副本流量分布 |
| 并发 | 各服务在途请求 | Time series | `sum by (service) (kubelab_http_requests_in_flight)` |
| 业务 | 订单结果分布 | Pie chart | `sum by (outcome) (kubelab_order_requests_total)` |
| 业务 | 商品详情查询次数 | Time series | `sum by (product_id) (rate(kubelab_product_views_total[1m]))` |
| 业务 | 库存查询（按结果） | Time series | `sum by (result) (rate(kubelab_inventory_queries_total[1m]))` |
| 依赖 | 订单调用上游服务速率 | Time series | `sum by (target, outcome) (rate(kubelab_order_upstream_requests_total[1m]))` |
| 采集 | 抓取目标状态 | Table | 即时查询 `up{job="kubelab-apps"}` |

### 4.5 平台监控页面 `platform/app/observability/`

| 文件 | 职责 |
| --- | --- |
| `platform/app/observability/status.py` | `ObservabilityController(resources).status()` 读取 `monitoring` 命名空间中的 Prometheus 与 Grafana Deployment、Service 和就绪副本数 |
| `platform/app/observability/routes.py` | `GET /observability` 渲染监控状态页，提供 Grafana、Prometheus 本机链接与部署说明 |
| `platform/app/templates/observability.html` | 展示组件状态表格、指标说明和访问指引 |

- 依赖 `connect()` 和 `API_ERRORS`，与其他模块保持相同的错误转换方式。
- 命名空间或组件不存在时返回「未部署」状态而非错误，页面仍然可读；集群连接或权限失败时在页面显示错误提示。
- 链接地址默认 `http://127.0.0.1:3000/`（Grafana）和 `http://127.0.0.1:9090/`（Prometheus），可通过环境变量 `KUBELAB_GRAFANA_URL`、`KUBELAB_PROMETHEUS_URL` 覆盖。
- 左侧导航新增「监控看板」入口，`platform/app/main.py` 注册对应路由。
- 状态读取接口同时提供 `GET /api/v1/observability` JSON 响应，便于脚本检查组件状态。

### 4.6 脚本设计

`scripts/start-observability.py`：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--context` | `KUBELAB_KUBE_CONTEXT` 或 `minikube` | kubectl 上下文 |
| `--deploy-only` | 关闭 | 只应用 Kustomize 清单并等待部署就绪，不启动端口转发 |
| `--grafana-port` | `3000` | Grafana 本机端口 |
| `--prometheus-port` | `9090` | Prometheus 本机端口 |

- 使用 `kubectl --context <context> apply -k observability/` 部署清单。
- 等待 `deployment/prometheus` 和 `deployment/grafana` 在 `monitoring` 命名空间可用，超时 180 秒。
- 非 `--deploy-only` 时启动两个 `kubectl port-forward` 子进程并打印访问地址，按 Ctrl+C 或脚本退出时终止转发子进程。

`scripts/start-local.py`：

- 在构建商城镜像后调用 `start-observability.py --context <profile> --deploy-only` 部署监控组件。
- 新增 `--skip-observability` 参数跳过监控部署，适配离线环境。
- 启动完成后在终端和 README 中说明使用 `python scripts/start-observability.py --context <profile>` 打开 Grafana 看板。

## 5. 错误与边界处理

| 场景 | 处理 |
| --- | --- |
| `/metrics` 请求自身 | 中间件跳过，不计入业务请求指标 |
| 未匹配路由（如未知路径 404） | `route` 标签记为 `unmatched`，避免任意路径造成高基数 |
| 业务处理抛出未捕获异常 | 记录状态码 `500`，在途数在 `finally` 中扣减，异常继续向上传播 |
| 请求未携带有效商品 ID（库存 404） | 业务指标 `product_id` 记为 `unknown` |
| 订单上游连接失败 | `kubelab_order_upstream_requests_total` 的 `outcome` 记为 `error`，订单结果记为 `upstream_error` |
| 应用镜像未提供 `/metrics` | 平台仍写入抓取注解，Prometheus 目标显示为不可用，不影响应用运行 |
| 升级前已部署的商城 Pod 缺少注解 | 需清理商城应用后重新一键部署，README 与操作说明中说明 |
| Prometheus/Grafana 未部署或命名空间不存在 | 平台监控页面显示未部署指引；Prometheus 自身抓取列表为空 |
| 本机 3000 或 9090 端口被占用 | `start-observability.py` 通过参数指定其他本机端口 |
| Grafana/Prometheus Pod 拉取镜像失败 | 应用清单等待部署就绪超时并输出 kubectl 诊断；可预拉镜像或使用 `--skip-observability` |
| 监控读取失败（权限、连接） | 平台页面显示统一错误提示，不影响其他功能 |

## 6. 测试与验证计划

### 6.1 单元测试

- `examples/store/product/tests/test_main.py`：
  - `/metrics` 返回 200 与 Prometheus 文本格式。
  - 请求商品详情后 `kubelab_http_requests_total` 使用路由模板标签且 `status="200"`。
  - `kubelab_product_views_total` 在成功查询后递增。
- `examples/store/inventory/tests/test_main.py`：
  - 库存查询成功与未知商品分别在业务指标中记录 `found` 与 `not_found` / `unknown`。
- `examples/store/order/tests/test_main.py`：
  - 成功下单记录 `outcome="success"`，库存不足记录 `outcome="insufficient_stock"`。
  - HTTP 指标路由使用路由模板，`/metrics` 不增加请求计数。
  - 上游调用指标在正常响应时记录目标与状态码。
- `platform/tests/test_observability.py`：
  - 监控状态控制器汇总 Deployment 就绪副本与 Service 状态；命名空间缺失时返回未部署。
  - Prometheus 配置 YAML 可解析且包含 Pod 角色抓取任务、注解过滤与端口/路径重写。
  - Grafana 数据源 UID 与看板 JSON 中引用的数据源 UID 一致。
  - 看板 JSON 可解析，包含预期面板且引用的自定义指标均与微服务暴露的指标一致。
- 更新 `platform/tests/test_cluster.py` 与 `platform/tests/test_store.py`：
  - 普通应用和商城 Deployment 的 Pod 模板包含 `prometheus.io/scrape=true`、正确端口和 `/metrics` 路径注解。

### 6.2 手工联调步骤

1. 构建并启动本地环境：`python scripts/start-local.py`（已包含商城镜像构建和监控清单部署）。
2. 在平台「商城示例」一键部署商城；确认三个 Pod 就绪且带有抓取注解：

   ```sh
   kubectl --context kubelab-local -n kubelab get pods --show-labels
   kubectl --context kubelab-local -n monitoring get pods,svc
   ```

3. 直接查看服务指标：

   ```sh
   kubectl --context kubelab-local -n kubelab port-forward svc/store-product 8000:8000
   curl http://127.0.0.1:8000/metrics
   ```

4. 启动端口转发并打开 Grafana：

   ```sh
   python scripts/start-observability.py --context kubelab-local
   ```

   浏览器打开 `http://127.0.0.1:3000/`，进入 `KubeLab` 文件夹的「KubeLab 商城可观测性总览」看板；打开 `http://127.0.0.1:9090/targets` 确认 `kubelab-apps` 三个目标均为 `UP`。
5. 在订单页面提交几笔订单（含库存不足），在商品服务页面或 HPA 页面启动压力测试，观察总请求速率、各服务/Pod 请求曲线、P95 延迟、错误率、订单结果与商品查询面板随请求变化；扩容后各 Pod 曲线显示流量分布。
6. 打开平台左侧「监控看板」，确认显示 Prometheus 与 Grafana 的就绪状态和访问入口。
7. 在 `platform/`、`examples/store/product/`、`examples/store/inventory/`、`examples/store/order/` 下分别执行 `python -m unittest discover -s tests -v`。

## 7. 验收标准

1. 三个商城服务的 `/metrics` 可返回 Prometheus 格式指标，包含 HTTP 请求数、耗时直方图、在途请求和各自的业务指标。
2. 平台新建普通应用和商城应用时，Pod 模板自动带有正确的 `prometheus.io/*` 抓取注解。
3. 执行监控部署脚本后，`monitoring` 命名空间的 Prometheus 与 Grafana 均就绪，Prometheus 能自动发现并抓取 `kubelab` 命名空间的商城 Pod。
4. Grafana 自动配置 Prometheus 数据源并加载「KubeLab 商城可观测性总览」看板，面板查询在商城负载下有数据且展示正确。
5. `scripts/start-local.py` 默认部署监控组件并可通过 `--skip-observability` 跳过；`scripts/start-observability.py` 可部署并建立本机访问转发。
6. 平台 `/observability` 页面和 JSON 接口可以展示监控组件状态，组件未部署时给出清晰指引。
7. 新增单元测试与原有测试全部通过，相关 README 与设计文档同步更新。

## 8. 后续可扩展方向

- 加入 node-exporter 与 kube-state-metrics，在 Grafana 中展示节点资源、Deployment 期望/就绪副本和 Pod 重启指标。
- 配置 Prometheus 告警规则（如 5xx 错误率、P95 延迟、采集目标不可用）并接入 Alertmanager 与平台告警页面。
- 为 Prometheus 配置持久化卷或远程写入，保留跨重启的历史数据。
- 在平台应用详情页内嵌延迟曲线和错误率图表，并支持按应用动态生成 Grafana 看板链接。
- 为更多语言和框架的用户应用提供指标接入模板，并在部署表单中开关抓取注解。
- 接入 OpenTelemetry Trace 与日志聚合，实现指标、日志、链路的统一可观测性。
