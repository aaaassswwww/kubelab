from fastapi import FastAPI, HTTPException

app = FastAPI(title="KubeLab Inventory Service")

STOCK = {"p1": 5, "p2": 12, "p3": 0}


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "inventory"}


@app.get("/api/inventory/{product_id}")
async def get_inventory(product_id: str):
    available = STOCK.get(product_id)
    if available is None:
        raise HTTPException(status_code=404, detail="商品不存在。")
    return {"product_id": product_id, "available": available}
