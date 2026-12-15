# 商品服务提供供订单页查询的目录与单商品接口。
# 商品标识与库存服务的标识一致，便于跨服务查询。
# 各副本使用同一份预置数据，便于观察流量分发。
from fastapi import FastAPI, HTTPException

app = FastAPI(title="KubeLab Product Service")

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
async def get_product(product_id: str):
    product = PRODUCTS.get(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="商品不存在。")
    return product
