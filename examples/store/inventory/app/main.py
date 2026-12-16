# 库存服务根据商品 ID 返回当前演示库存。
# 固定数据让正常下单、库存不足和未知商品场景可重复。
from fastapi import FastAPI, HTTPException
from prometheus_client import Counter

from app.metrics import metrics_response, setup_metrics

app = FastAPI(title="KubeLab Inventory Service")
setup_metrics(app, "store-inventory")
# 未知商品统一记为 unknown，使标签值数量保持有界。
INVENTORY_QUERIES = Counter(
    "kubelab_inventory_queries_total",
    "Inventory lookups by product and result.",
    ("product_id", "result"),
)

# 一组预置值可以稳定触发不同库存场景。
# 响应只描述可用数量，不对本地库存做写入。
STOCK = {"p1": 5, "p2": 12, "p3": 0}


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "inventory"}


@app.get("/metrics", include_in_schema=False)
# 库存服务的抓取入口与商品、订单保持一致。
# 相同的抓取配置可用于访问三个服务。
def metrics():
    return metrics_response()


# 订单服务从 available 字段提取实际数量。
# 零库存是合法可用值，未知商品由不存在的键区分。
@app.get("/api/inventory/{product_id}")
# 库存业务指标区分已知商品与未找到的查询。
# 记录查询结果使订单页缺货提示可与上游故障区分。
async def get_inventory(product_id: str):
    # STOCK.get 的缺失值与数量零具有不同语义。
    # 使用商品 ID 与 available 构成跨服务接口契约。
    available = STOCK.get(product_id)
    if available is None:
        INVENTORY_QUERIES.labels(product_id="unknown", result="not_found").inc()
        raise HTTPException(status_code=404, detail="商品不存在。")
    INVENTORY_QUERIES.labels(product_id=product_id, result="found").inc()
    return {"product_id": product_id, "available": available}
