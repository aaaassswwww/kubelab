# 服务接口约定

| 服务 | 方法与路径 | 说明 |
| --- | --- | --- |
| 商品列表 | `GET /api/products` | 返回商品对象数组。每个对象包含字符串 `id`、`name` 和数值 `price`。 |
| 商品详情 | `GET /api/products/{product_id}` | 返回单个商品对象。未知商品返回 404。 |
| 库存 | `GET /api/inventory/{product_id}` | 返回字符串 `product_id` 和非负整数 `available`。已知商品售罄时返回 200 和库存 0。未知商品返回 404。 |
| 订单 | `POST /api/orders` | 接收 `product_id` 和正整数 `quantity`。成功返回订单摘要，库存不足返回 409，参数错误返回 422。 |
| 订单页面 | `GET /`、`POST /order` | 显示商品列表并提交模拟订单。每笔订单都查询预置库存，库存数量固定。 |

| 商品 ID | 名称 | 单价 | 库存 |
| --- | --- | --- | --- |
| `p1` | 无线鼠标 | 10 | 5 |
| `p2` | USB 键盘 | 25 | 12 |
| `p3` | 显示器支架 | 40 | 0 |

## 商城部署约定

| 服务 | Deployment 和 Service 名称 | 默认镜像 | 访问 |
| --- | --- | --- | --- |
| 商品 | `store-product` | `kubelab/store-product:dev` | 集群内 |
| 库存 | `store-inventory` | `kubelab/store-inventory:dev` | 集群内 |
| 订单 | `store-order` | `kubelab/store-order:dev` | 本机浏览器 |

三个服务在 `kubelab` 命名空间使用 `8000/TCP`。容器通过 `0.0.0.0:8000` 提供 HTTP，请保留 `GET /healthz` 作为就绪探针。平台向订单容器注入 `PRODUCT_SERVICE_URL=http://store-product:8000` 和 `INVENTORY_SERVICE_URL=http://store-inventory:8000`。订单服务将业务路径拼接在对应地址之后。

## 可观测性约定

三个商城服务均提供 `GET /metrics`，以 Prometheus 文本格式暴露指标，依赖 `prometheus-client`。平台创建普通应用和商城 Deployment 时会在 Pod 模板写入 `prometheus.io/scrape=true`、`prometheus.io/port=<容器端口>` 和 `prometheus.io/path=/metrics` 注解。指标名称、标签与 Grafana 看板见[可观测性设计](observability.md)。
