# 服务接口约定

在开发业务接口前，由商品、库存和订单服务负责人共同确定并记录：

| 项目 | 待确定内容 |
| --- | --- |
| 商品查询 | 路径、商品标识、返回字段、无商品时的响应 |
| 库存查询 | 路径、商品标识、返回字段、库存不足时的响应 |
| 模拟下单 | 路径、请求字段、返回字段、上游失败时的响应 |
| 服务访问 | 集群内 Service 名称与端口 |
| 健康检查 | 统一使用 `/healthz` |

订单数据不持久化；下单页面由订单服务提供。本文件只记录协作事项，不预先将尚未商定的 API 路径写成正式契约。

## 商城部署约定

| 服务 | Deployment 和 Service 名称 | 默认镜像 | 访问 |
| --- | --- | --- | --- |
| 商品 | `store-product` | `kubelab/store-product:dev` | 集群内 |
| 库存 | `store-inventory` | `kubelab/store-inventory:dev` | 集群内 |
| 订单 | `store-order` | `kubelab/store-order:dev` | 本机浏览器 |

三个服务在 `kubelab` 命名空间使用 `8000/TCP`。容器通过 `0.0.0.0:8000` 提供 HTTP，请保留 `GET /healthz` 作为就绪探针。平台向订单容器注入 `PRODUCT_SERVICE_URL=http://store-product:8000` 和 `INVENTORY_SERVICE_URL=http://store-inventory:8000`。订单服务将业务路径拼接在对应地址之后。
