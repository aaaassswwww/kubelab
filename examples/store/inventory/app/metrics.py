# 为商城服务提供统一的 Prometheus 指标和 HTTP 请求观测。
# 路由标签使用 FastAPI 路由模板，避免路径参数造成高基数。
# /metrics 自身请求不计入业务指标，避免抓取行为放大计数。
import time

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.responses import Response
from starlette.routing import Match

METRICS_PATH = "/metrics"
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

HTTP_REQUESTS = Counter(
    "kubelab_http_requests_total",
    "HTTP requests handled by KubeLab store services.",
    ("service", "method", "route", "status"),
)
HTTP_DURATION = Histogram(
    "kubelab_http_request_duration_seconds",
    "HTTP request latency in seconds.",
    ("service", "method", "route"),
    buckets=LATENCY_BUCKETS,
)
HTTP_IN_FLIGHT = Gauge(
    "kubelab_http_requests_in_flight",
    "HTTP requests currently being processed.",
    ("service",),
)


# 优先使用路由匹配阶段写入 scope 的路由对象。
# 兼容未写入 route 的 Starlette 版本时，按路由表重新匹配一次。
# 未匹配的 404 等请求统一归类为 unmatched，限制标签数量。
def _route_path(request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if path:
        return path
    for candidate in getattr(request.app.router, "routes", ()):
        try:
            match, _ = candidate.matches(request.scope)
        except Exception:
            continue
        if match == Match.FULL:
            return getattr(candidate, "path", None) or "unmatched"
    return "unmatched"


def setup_metrics(app, service: str) -> None:
    if getattr(app.state, "kubelab_metrics_installed", False):
        return
    app.state.kubelab_metrics_installed = True

    @app.middleware("http")
    async def observe_http(request, call_next):
        if request.url.path == METRICS_PATH:
            return await call_next(request)
        method = request.method
        status = "500"
        started = time.perf_counter()
        HTTP_IN_FLIGHT.labels(service=service).inc()
        try:
            response = await call_next(request)
            status = str(response.status_code)
            return response
        finally:
            elapsed = time.perf_counter() - started
            route = _route_path(request)
            HTTP_IN_FLIGHT.labels(service=service).dec()
            HTTP_REQUESTS.labels(service=service, method=method, route=route, status=status).inc()
            HTTP_DURATION.labels(service=service, method=method, route=route).observe(elapsed)


def metrics_response() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
