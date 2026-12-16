# 商城示例

商品、库存和订单服务各自有 Python 入口、依赖文件和 Dockerfile。订单页面查询商品列表，下单时按商品 ID 查询详情和库存并返回模拟订单结果。商品和库存使用预置数据。

本地联调时，分别在三个服务目录安装各自的 `requirements.txt`，并运行 `python -m uvicorn app.main:app --port <端口>`。商品、库存、订单依次使用 8001、8002、8003。浏览器打开 `http://127.0.0.1:8003/`。选择无线鼠标，购买 2 件时应显示总价 20，购买 6 件时应提示库存不足。

集群联调按[平台部署说明](../../platform/app/automation/README.md)构建三个镜像，再从 KubeLab 部署商城。接口与数据见[服务接口约定](../../docs/interfaces.md)，扩缩容演示见[负载脚本说明](../../scripts/README.md)。

三个服务均通过 `GET /metrics` 暴露 Prometheus 指标，包括 HTTP 请求数、耗时直方图、在途请求、订单结果、上游依赖调用、商品查询和库存查询指标。本地启动服务后可直接访问 `http://127.0.0.1:<端口>/metrics` 查看；集群抓取与 Grafana 看板见[可观测性设计](../../docs/observability.md)。
