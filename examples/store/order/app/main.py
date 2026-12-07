import os
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

app = FastAPI(title="KubeLab Order Service")

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

PRODUCT_SERVICE_URL = os.getenv("PRODUCT_SERVICE_URL", "http://127.0.0.1:8001").rstrip("/")
INVENTORY_SERVICE_URL = os.getenv("INVENTORY_SERVICE_URL", "http://127.0.0.1:8002").rstrip("/")
REQUEST_TIMEOUT = float(os.getenv("STORE_REQUEST_TIMEOUT", "3"))


def _url(base: str, path: str) -> str:
    return f"{base}/{path.lstrip('/')}"


def _extract_products(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("products", "items", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _product_id(product: dict[str, Any]) -> str:
    return str(product.get("id") or product.get("sku") or product.get("product_id") or "")


def _stock(payload: dict[str, Any]) -> int | None:
    for key in ("available", "stock", "quantity", "inventory"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    return None


async def _get_json(url: str) -> tuple[int, Any]:
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        try:
            response = await client.get(url)
        except httpx.RequestError as exc:
            raise RuntimeError(f"无法连接上游服务：{exc}") from exc
    if not response.content:
        return response.status_code, {}
    try:
        return response.status_code, response.json()
    except ValueError as exc:
        raise RuntimeError("上游服务返回了无效的 JSON。") from exc


async def _fetch_products() -> tuple[list[dict[str, Any]], str | None]:
    for path in ("api/products", "products"):
        try:
            status, payload = await _get_json(_url(PRODUCT_SERVICE_URL, path))
        except RuntimeError as exc:
            return [], str(exc)
        if status == 200:
            products = _extract_products(payload)
            if products:
                return products, None
            return [], "商品服务没有返回预置商品。"
        if status not in (404, 405):
            return [], f"商品服务返回 HTTP {status}。"
    return [], "商品服务接口不可用。"


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "order"}


@app.get("/api/products")
async def list_products():
    products, error = await _fetch_products()
    if error:
        return JSONResponse(status_code=502, content={"detail": error})
    return {"products": products}


@app.get("/", response_class=HTMLResponse)
async def order_page(request: Request):
    products, error = await _fetch_products()
    return templates.TemplateResponse(
        request=request,
        name="order.html",
        context={"products": products, "error": error},
    )


async def _create_order(product_id: str, quantity: int) -> tuple[int, dict[str, Any]]:
    product_id = product_id.strip()
    if not product_id:
        return 422, {"detail": "请选择商品。"}
    if quantity < 1:
        return 422, {"detail": "下单数量必须大于 0。"}

    product_payload: dict[str, Any] | None = None
    for path in (f"api/products/{product_id}", f"products/{product_id}"):
        try:
            status, payload = await _get_json(_url(PRODUCT_SERVICE_URL, path))
        except RuntimeError as exc:
            return 502, {"detail": str(exc)}
        if status == 200 and isinstance(payload, dict):
            product_payload = payload
            break
        if status not in (404, 405):
            return 502, {"detail": f"商品服务返回 HTTP {status}。"}
    if product_payload is None:
        return 404, {"detail": f"商品 {product_id} 不存在。"}

    inventory_payload: dict[str, Any] | None = None
    inventory_error: str | None = None
    for path in (f"api/inventory/{product_id}", f"inventory/{product_id}"):
        try:
            status, payload = await _get_json(_url(INVENTORY_SERVICE_URL, path))
        except RuntimeError as exc:
            return 502, {"detail": str(exc)}
        if status == 200 and isinstance(payload, dict):
            inventory_payload = payload
            break
        if status not in (404, 405):
            inventory_error = f"库存服务返回 HTTP {status}。"
            break
    if inventory_payload is None:
        return 502, {"detail": inventory_error or f"库存查询失败：商品 {product_id} 不存在。"}

    available = _stock(inventory_payload)
    if available is None:
        return 502, {"detail": "库存服务未返回有效库存数量。"}
    if quantity > available:
        return 409, {
            "detail": "库存不足。",
            "product_id": product_id,
            "requested": quantity,
            "available": available,
        }

    name = product_payload.get("name") or product_payload.get("title") or product_id
    price = product_payload.get("price")
    return 200, {
        "status": "ok",
        "product_id": product_id,
        "product_name": name,
        "quantity": quantity,
        "price": price,
        "total": (price * quantity) if isinstance(price, (int, float)) and not isinstance(price, bool) else None,
        "message": "模拟下单成功",
    }


@app.post("/api/orders")
async def create_order(payload: dict[str, Any]):
    product_id = str(payload.get("product_id") or payload.get("sku") or "")
    try:
        quantity = int(payload.get("quantity", 0))
    except (TypeError, ValueError):
        return JSONResponse(status_code=422, content={"detail": "数量必须是整数。"})
    status, result = await _create_order(product_id, quantity)
    return JSONResponse(status_code=status, content=result)


@app.post("/order")
async def create_order_form(request: Request):
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        payload = await request.json()
        product_id = str(payload.get("product_id") or payload.get("sku") or "")
        try:
            quantity = int(payload.get("quantity", 0))
        except (TypeError, ValueError):
            quantity = 0
    else:
        form = await request.form()
        product_id = str(form.get("product_id") or "")
        try:
            quantity = int(form.get("quantity", 0))
        except (TypeError, ValueError):
            quantity = 0

    status, result = await _create_order(product_id, quantity)
    products, error = await _fetch_products()
    return templates.TemplateResponse(
        request=request,
        name="order.html",
        status_code=status,
        context={
            "products": products,
            "error": error,
            "order_error": None if status == 200 else str(result.get("detail", "下单失败")),
            "order_result": result if status == 200 else None,
        },
    )
