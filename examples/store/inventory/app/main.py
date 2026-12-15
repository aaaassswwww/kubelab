# 库存服务根据商品 ID 返回当前演示库存。
# 固定数据让正常下单、库存不足和未知商品场景可重复。
from fastapi import FastAPI, HTTPException

app = FastAPI(title="KubeLab Inventory Service")

# 一组预置值可以稳定触发不同库存场景。
# 响应只描述可用数量，不对本地库存做写入。
STOCK = {"p1": 5, "p2": 12, "p3": 0}


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "inventory"}


# 订单服务从 available 字段提取实际数量。
# 零库存是合法可用值，未知商品由不存在的键区分。
@app.get("/api/inventory/{product_id}")
async def get_inventory(product_id: str):
    # STOCK.get 的缺失值与数量零具有不同语义。
    # 使用商品 ID 与 available 构成跨服务接口契约。
    available = STOCK.get(product_id)
    if available is None:
        raise HTTPException(status_code=404, detail="商品不存在。")
    return {"product_id": product_id, "available": available}
