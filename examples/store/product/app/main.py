# 商品服务提供供订单页查询的目录与单商品接口。
# 商品标识与库存服务的标识一致，便于跨服务查询。
# 各副本使用同一份预置数据，便于观察流量分发。
import os

from fastapi import FastAPI, HTTPException, Response
from prometheus_client import Counter

from app.metrics import metrics_response, setup_metrics

app = FastAPI(title="KubeLab Product Service")
# Prometheus HTTP 指标服务名与 Kubernetes Deployment 名称一致。
setup_metrics(app, "store-product")
# 成功查询次数按已知商品 ID 归类，未知商品不会进入此计数器。
PRODUCT_VIEWS = Counter(
    "kubelab_product_views_total",
    "Successful product detail lookups.",
    ("product_id",),
)

# Pod 名由 Kubernetes 注入，容器不需要查询集群 API。
# 普通商品查询保持相同响应，只有压测请求会标注应答副本。
# 本机独立运行或旧部署缺少环境变量时仍可正常查询商品。
POD_NAME = os.getenv("KUBELAB_POD_NAME")

# 预置价格用于验证模拟金额和页面展示。
# 每个 Pod 启动时加载相同商品字典。
PRODUCTS = {
    "p1": {"id": "p1", "name": "无线鼠标", "price": 10},
    "p2": {"id": "p2", "name": "USB 键盘", "price": 25},
    "p3": {"id": "p3", "name": "显示器支架", "price": 40},
}


# 商城 Deployment 使用这个路径做 HTTP 就绪探针。
# 商品详情接口同时被订单服务和集群压力测试使用。
@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "product"}


@app.get("/metrics", include_in_schema=False)
# 商品请求可在看板上分别按路由、Pod 和商品维度观察。
# 请求进入旧镜像时，平台需等待镜像升级后才能发现这个端点。
def metrics():
    return metrics_response()


@app.get("/api/products")
async def list_products():
    return list(PRODUCTS.values())


# 单商品路由接受路径中的商品标识。
# 未知商品给订单服务可识别的 404 状态。
@app.get("/api/products/{product_id}")
# 压测响应中的 Pod 名是某一次请求实际到达的副本标识。
# Prometheus 观察的是多个抓取周期中的统计，与单轮压测报告互补。
async def get_product(product_id: str, response: Response, load_test: str | None = None):
    product = PRODUCTS.get(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="商品不存在。")
    PRODUCT_VIEWS.labels(product_id=product_id).inc()
    # 统计的副本身份与真正返回 HTTP 200 的商品 Pod 一致。
    # 查不到商品时保留原有错误语义，压测也不会把错误计入 Pod 成功数。
    if POD_NAME and load_test:
        response.headers["X-Kubelab-Pod"] = POD_NAME
    return product
