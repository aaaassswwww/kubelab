# 商品服务提供供订单页查询的目录与单商品接口。
# 商品标识与库存服务的标识一致，便于跨服务查询。
# 各副本使用同一份预置数据，便于观察流量分发。
import os

from fastapi import FastAPI, HTTPException, Response

app = FastAPI(title="KubeLab Product Service")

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


@app.get("/api/products")
async def list_products():
    return list(PRODUCTS.values())


# 单商品路由接受路径中的商品标识。
# 未知商品给订单服务可识别的 404 状态。
@app.get("/api/products/{product_id}")
async def get_product(product_id: str, response: Response, load_test: str | None = None):
    product = PRODUCTS.get(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="商品不存在。")
    # 统计的副本身份与真正返回 HTTP 200 的商品 Pod 一致。
    # 查不到商品时保留原有错误语义，压测也不会把错误计入 Pod 成功数。
    if POD_NAME and load_test:
        response.headers["X-Kubelab-Pod"] = POD_NAME
    return product
