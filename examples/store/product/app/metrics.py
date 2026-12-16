# 为商城服务提供统一的 Prometheus 指标和 HTTP 请求观测。
# 路由标签使用 FastAPI 路由模板，避免路径参数造成高基数。
# /metrics 自身请求不计入业务指标，避免抓取行为放大计数。
# 服务分别构建镜像，指标模块随各自运行时安装。
# 三个版本的指标名称、标签和直方图边界采用共同约定。
# 看板按同一指标名查询不同 Pod，服务标签用于归类。
import time

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.responses import Response
from starlette.routing import Match

# 抓取路径是 Deployment 注解与应用路由的共同约定。
# Prometheus 请求该路径只取得当前注册表快照。
# 直方图桶值使用秒，与看板里的耗时单位一致。
# 不同服务使用相同的桶，允许按部署组汇总分位数。
METRICS_PATH = "/metrics"
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

# 请求计数提供每种响应状态的累计值。
# 看板用时间窗口内的变化率计算吞吐和错误率。
# method 和模板路由可用于区分不同业务操作。
HTTP_REQUESTS = Counter(
    "kubelab_http_requests_total",
    "HTTP requests handled by KubeLab store services.",
    ("service", "method", "route", "status"),
)
# 每次完成的请求为直方图提供一条耗时观测。
# 多 Pod 聚合先按桶边界汇总计数，再计算分位数。
# 状态码只出现在请求计数中，避免扩大直方图序列数量。
# 每个副本从自己的请求中累计桶计数。
# 保留统一桶边界才能正确合并多个副本的直方图。
HTTP_DURATION = Histogram(
    "kubelab_http_request_duration_seconds",
    "HTTP request latency in seconds.",
    ("service", "method", "route"),
    buckets=LATENCY_BUCKETS,
)
# 在途请求是当前值，可随请求进入与退出增长或下降。
# 在途数与累计计数能区分处理中的压力和已经完成的吞吐。
# 服务各副本拥有独立注册表，抓取端补充 Pod 标签。
HTTP_IN_FLIGHT = Gauge(
    "kubelab_http_requests_in_flight",
    "HTTP requests currently being processed.",
    ("service",),
)


# 优先使用路由匹配阶段写入 scope 的路由对象。
# 兼容未写入 route 的 Starlette 版本时，按路由表重新匹配一次。
# 未匹配的 404 等请求统一归类为 unmatched，限制标签数量。
def _route_path(request) -> str:
    # ASGI scope 在路由匹配后可提供实际选中的路径模板。
    # 模板把商品 ID 等变量折叠成同一时间序列。
    # 在中间件回退匹配时沿用当前请求的方法和路径。
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    # 已解析的路由模板优先于手工重新匹配。
    # 订单表单路径和动态商品查询各使用自己的固定模板。
    if path:
        return path
    # 只有完整匹配才能作为已选中的路由。
    # 部分匹配可能只是 HTTP 方法不受支持，不能当作正常命中。
    # 路由表中其他类型的对象可能无法直接匹配，继续检查下一个。
    for candidate in getattr(request.app.router, "routes", ()):
        try:
            match, _ = candidate.matches(request.scope)
        except Exception:
            continue
        # 动态参数在路由匹配阶段解析。
        # 这里记录的是模板表示，避免把请求中的具体标识作为标签。
        if match == Match.FULL:
            return getattr(candidate, "path", None) or "unmatched"
    return "unmatched"


# 注册状态绑定 FastAPI 实例，避免一次请求经过重复中间件。
# 传入的服务名与 Deployment 名保持一致，便于跨面板关联。
# Python 进程重启时指标重新累计，速率计算需处理计数器重置。
def setup_metrics(app, service: str) -> None:
    if getattr(app.state, "kubelab_metrics_installed", False):
        return
    app.state.kubelab_metrics_installed = True

    @app.middleware("http")
    # 业务流量先记在途，正常和异常退出都走同一结算区。
    # 单调时钟用于计算经过时间，系统时钟调整不会扰动耗时。
    async def observe_http(request, call_next):
        # 抓取本身不参加业务统计，也不增加在途 Gauge。
        # 这样调整采样频率不会改变应用请求速率。
        if request.url.path == METRICS_PATH:
            return await call_next(request)
        method = request.method
        # 默认状态用于未处理异常直接退出的路径。
        # 正常响应回来后替换为框架实际的 HTTP 状态码。
        status = "500"
        started = time.perf_counter()
        # 只给明确服务的 Gauge 子序列增加计数。
        # 同一处理过程在 finally 里扣减这个子序列。
        HTTP_IN_FLIGHT.labels(service=service).inc()
        try:
            # 仍由框架返回原来的内容、状态和异常。
            # 等待下游返回后才能取得路由对象和响应状态。
            response = await call_next(request)
            status = str(response.status_code)
            return response
        finally:
            # 在 finally 记录请求结果也能覆盖中断和异常分支。
            # 在途数在收尾时回落，与开始时的增量一一对应。
            # 结束时读取路由，确保统计按模板汇集。
            elapsed = time.perf_counter() - started
            route = _route_path(request)
            HTTP_IN_FLIGHT.labels(service=service).dec()
            # 一个请求无论成功或失败都计入一次结果。
            # 比较请求速率与错误速率使用同一套业务标签边界。
            HTTP_REQUESTS.labels(service=service, method=method, route=route, status=status).inc()
            HTTP_DURATION.labels(service=service, method=method, route=route).observe(elapsed)


# 客户端库序列化当前注册表中的计数、Gauge 和直方图。
# 响应 Content-Type 与抓取器的文本协议约定一致。
# 此响应也包含各服务单独注册的业务指标。
def metrics_response() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
