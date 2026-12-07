from fastapi import FastAPI, HTTPException

app = FastAPI(title="KubeLab Product Service")

PRODUCTS = {
    "p1": {"id": "p1", "name": "无线鼠标", "price": 10},
    "p2": {"id": "p2", "name": "USB 键盘", "price": 25},
    "p3": {"id": "p3", "name": "显示器支架", "price": 40},
}


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "product"}


@app.get("/api/products")
async def list_products():
    return list(PRODUCTS.values())


@app.get("/api/products/{product_id}")
async def get_product(product_id: str):
    product = PRODUCTS.get(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="商品不存在。")
    return product
