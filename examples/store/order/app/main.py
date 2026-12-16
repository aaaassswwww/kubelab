# 订单服务把商品目录和库存查询组合为可演示的下单流程。
# 订单的 HTML 表单与 JSON 接口共用业务校验。
# 集群内名称由部署模块注入；独立运行时使用本机端口。
import os
from pathlib import Path
import time
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from prometheus_client import Counter, Histogram

from app.metrics import LATENCY_BUCKETS, metrics_response, setup_metrics

app = FastAPI(title="KubeLab Order Service")
setup_metrics(app, "store-order")

# 下单结果按 HTTP 状态归类，页面的每个下单请求只统计一次。
ORDER_REQUESTS = Counter(
    "kubelab_order_requests_total",
    "Order requests by outcome.",
    ("outcome",),
)
# 上游调用指标用于观察订单对商品和库存服务的依赖。
UPSTREAM_REQUESTS = Counter(
    "kubelab_order_upstream_requests_total",
    "Outbound requests made by the order service.",
    ("target", "outcome"),
)
UPSTREAM_DURATION = Histogram(
    "kubelab_order_upstream_request_duration_seconds",
    "Outbound request latency from the order service in seconds.",
    ("target",),
    buckets=LATENCY_BUCKETS,
)
ORDER_OUTCOMES = {
    200: "success",
    404: "not_found",
    409: "insufficient_stock",
    422: "invalid",
    502: "upstream_error",
}

# 订单模板通过当前模块路径定位。
# 本机三个服务可用不同端口，集群则由环境变量注入 DNS 名称。
# 金额来自商品服务，同一商品可在多个订单请求中重复查询。
BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

PRODUCT_SERVICE_URL = os.getenv("PRODUCT_SERVICE_URL", "http://127.0.0.1:8001").rstrip("/")
INVENTORY_SERVICE_URL = os.getenv("INVENTORY_SERVICE_URL", "http://127.0.0.1:8002").rstrip("/")
REQUEST_TIMEOUT = float(os.getenv("STORE_REQUEST_TIMEOUT", "3"))


# 调用者使用相对 API 路径，基础 URL 由环境决定。
# 这里只规范化路径拼接所需的分隔斜杠。
def _url(base: str, path: str) -> str:
    return f"{base}/{path.lstrip('/')}"


# 目录接口兼容直接返回列表以及历史实现使用的对象包装。
# 找不到目录列表时返回空集合，由调用者生成业务提示。
def _extract_products(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("products", "items", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


# 统一生成可用于表单选项值及下单请求的商品标识。
# 早期商品服务可能采用 sku 字段作为同一用途。
def _product_id(product: dict[str, Any]) -> str:
    return str(product.get("id") or product.get("sku") or product.get("product_id") or "")


# 库存服务的数量字段有兼容写法。
# 布尔值在 Python 看似数值，但不代表有效的库存数量。
# 成功找到数值后按整数统计，便于与表单数量比较。
def _stock(payload: dict[str, Any]) -> int | None:
    for key in ("available", "stock", "quantity", "inventory"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    return None


# 根据已配置的上游基础地址推断目标名称。
# 未知地址归类为 other，避免任意 URL 进入指标标签。
# 归类只采用商品和库存两种上游，地址变动不会增加标签。
# 组合请求中的重试仍属于同一个上游类别。
def _upstream_target(url: str) -> str:
    if url.startswith(f"{PRODUCT_SERVICE_URL}/"):
        return "product"
    if url.startswith(f"{INVENTORY_SERVICE_URL}/"):
        return "inventory"
    return "other"


# 每次真实上游请求都记录目标、结果和耗时。
# 业务失败不影响观测，调用失败时结果记为 error。
# 上游请求的错误和耗时可用于定位订单页的依赖问题。
# 这里采用同一次调用的起始时刻计算耗时，便于跨分支核对。
def _record_upstream(target: str, outcome: str, started: float) -> None:
    UPSTREAM_REQUESTS.labels(target=target, outcome=outcome).inc()
    UPSTREAM_DURATION.labels(target=target).observe(time.perf_counter() - started)


# 发出实际 HTTP 请求，从 Kubernetes Service 访问其他微服务。
# 请求超时或无法连接时，转换为适合网页和 API 响应的错误。
# 保留上游 HTTP 状态，调用方据此判断是否尝试兼容路径。
# 标记以真正发出的上游请求为单位，页面和 JSON 接口共享统计。
# 上游指标与下单结果采用不同统计口径。
async def _get_json(url: str) -> tuple[int, Any]:
    target = _upstream_target(url)
    started = time.perf_counter()
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        try:
            response = await client.get(url)
        except httpx.RequestError as exc:
            _record_upstream(target, "error", started)
            raise RuntimeError(f"无法连接上游服务：{exc}") from exc
    _record_upstream(target, str(response.status_code), started)
    if not response.content:
        # 服务端可能正常返回 HTTP 状态但不带响应体。
        # 此时用空对象表示结果，供各业务调用方进一步校验。
        # 非 JSON 正文视为上游数据格式异常并给出明确提示。
        return response.status_code, {}
    try:
        return response.status_code, response.json()
    except ValueError as exc:
        raise RuntimeError("上游服务返回了无效的 JSON。") from exc


# 优先访问当前接口约定，然后兼容早期目录路径。
# 特定 404 或 405 允许尝试备用路径，其他错误直接反馈。
async def _fetch_products() -> tuple[list[dict[str, Any]], str | None]:
    for path in ("api/products", "products"):
        try:
            status, payload = await _get_json(_url(PRODUCT_SERVICE_URL, path))
        except RuntimeError as exc:
            # 连接异常意味着本次上游请求没有取得 HTTP 结果。
            # 该诊断直接返回给页面，以区分断连与商品目录为空。
            return [], str(exc)
        if status == 200:
            products = _extract_products(payload)
            if products:
                return products, None
            return [], "商品服务没有返回预置商品。"
        if status not in (404, 405):
            # 兼容路径查询成功却没有商品时保留明确的空目录诊断。
            # 商品列表为空会使页面无法生成有效的商品选项。
            return [], f"商品服务返回 HTTP {status}。"
    return [], "商品服务接口不可用。"


@app.get("/healthz")
# 健康检查只表明订单进程已经可以响应 HTTP。
# 下单路径仍会单独检查商品和库存依赖。
def healthz():
    return {"status": "ok", "service": "order"}


@app.get("/metrics", include_in_schema=False)
# 统一导出 HTTP 指标、下单结果和上游调用数据。
# 抓取请求由父模块排除在业务请求计数之外。
def metrics():
    return metrics_response()


@app.get("/api/products")
# JSON 商品列表复用订单页的真实上游读取。
# 当上游失败时用 502 告知使用者检查依赖服务。
async def list_products():
    products, error = await _fetch_products()
    if error:
        return JSONResponse(status_code=502, content={"detail": error})
    return {"products": products}


@app.get("/", response_class=HTMLResponse)
# 初始 HTML 页面会渲染商品服务提供的选项。
# 读取失败也会渲染页面，并显示诊断供用户刷新重试。
async def order_page(request: Request):
    products, error = await _fetch_products()
    return templates.TemplateResponse(
        request=request,
        name="order.html",
        context={"products": products, "error": error},
    )


# 统一记录两个下单入口的结果分类后再返回原始业务响应。
# 未映射的状态码归入 error，保持指标标签有界。
# 记录的是业务操作结论，库存不足与上游不可用可分别观察。
# 入口处复用业务结果，避免 HTML 与 JSON 重复记录同一订单。
async def _create_order(product_id: str, quantity: int) -> tuple[int, dict[str, Any]]:
    status, result = await _create_order_result(product_id, quantity)
    ORDER_REQUESTS.labels(outcome=ORDER_OUTCOMES.get(status, "error")).inc()
    return status, result


# 集中校验商品标识与数量，两个下单入口均沿用。
# 确认商品存在之后才查询库存，避免为无效商品发起第二次调用。
# 库存值来自库存服务，数量超过库存时返回 409 并附可用数量。
# 有明确单价时计算模拟总价，供提交结果显示。
async def _create_order_result(product_id: str, quantity: int) -> tuple[int, dict[str, Any]]:
    product_id = product_id.strip()
    # 先处理空商品标识与非正数量，避免无效的上游请求。
    # 后续以同一个规范化商品 ID 访问两个不同服务。
    if not product_id:
        return 422, {"detail": "请选择商品。"}
    if quantity < 1:
        return 422, {"detail": "下单数量必须大于 0。"}

    # 商品详情提供订单显示名称和金额所需的数据。
    # 商品路由的 404 在兼容路径检查完成后转换为对应业务错误。
    # HTTP 状态成功但载荷类型无效时，仍需检查后备路径。
    product_payload: dict[str, Any] | None = None
    for path in (f"api/products/{product_id}", f"products/{product_id}"):
        try:
            status, payload = await _get_json(_url(PRODUCT_SERVICE_URL, path))
        except RuntimeError as exc:
            return 502, {"detail": str(exc)}
        if status == 200 and isinstance(payload, dict):
            product_payload = payload
            break
        # 非兼容路径场景的上游错误保留 HTTP 状态作为诊断。
        # 两个商品查询路径均找不到结果时返回找不到商品。
        if status not in (404, 405):
            return 502, {"detail": f"商品服务返回 HTTP {status}。"}
    if product_payload is None:
        return 404, {"detail": f"商品 {product_id} 不存在。"}

    inventory_payload: dict[str, Any] | None = None
    inventory_error: str | None = None
    # 库存查询与商品查询分别调用，并各自保留错误原因。
    # 需要识别上游地址是否可达和库存数据本身不可用。
    # 库存只由库存服务提供，订单服务根据返回值进行本次判断。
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

    # 库存信息格式异常需要提供上游错误提示。
    # 可用值为零时仍进入正常数量比较。
    # 库存不足返回请求数和库存数，便于页面提示可选数量。
    available = _stock(inventory_payload)
    if available is None:
        # 商品存在和库存查询成功之后，仍须比较下单量。
        # 边界情况可以用预置库存值本身和超出一件来验证。
        return 502, {"detail": "库存服务未返回有效库存数量。"}
    if quantity > available:
        return 409, {
            "detail": "库存不足。",
            "product_id": product_id,
            "requested": quantity,
            "available": available,
        # 金额按商品价格乘以本次输入数量计算。
        # 价格缺失时保留商品名称与数量，展示层可以按业务处理。
        # 数量和金额属于模拟结果，响应无需写入数据库。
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
# JSON 路由接受直接提供的商品 ID 或兼容 SKU。
# 数量解析失败返回字段校验错误，再由客户端修改输入。
# 订单成功或失败经过统一业务逻辑得到 HTTP 状态。
async def create_order(payload: dict[str, Any]):
    product_id = str(payload.get("product_id") or payload.get("sku") or "")
    try:
        quantity = int(payload.get("quantity", 0))
    except (TypeError, ValueError):
        return JSONResponse(status_code=422, content={"detail": "数量必须是整数。"})
    status, result = await _create_order(product_id, quantity)
    return JSONResponse(status_code=status, content=result)


@app.post("/order")
# 页面路由接受 HTML 表单和 JSON 请求。
# 提交后重新加载商品选项，让页面仍可继续下一轮操作。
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
        # 表单整数解析失败时交给共用业务校验解释错误。
        # 提交完成后重新读取商品列表，用户可以立即尝试下一笔。
        # 结果和错误放入各自模板上下文字段，界面可独立展示。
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
