# SSE 发送资源变更通知，浏览器收到通知后重新读取页面数据。
# 指标和诊断的呈现仍由普通 HTML 请求负责。
# 资源 Watch 能合并多个 Kubernetes 对象的变化，减少无效的整页刷新。
# Watch 的阻塞流放到工作线程，FastAPI 的异步事件循环负责向浏览器发送。
import asyncio
from contextlib import suppress
from threading import Event, Thread

from kubernetes import watch

from app.automation.load import JOB_NAME
from app.automation.store import PRODUCT_NAME
from app.cluster.resources import API_ERRORS, APP_NAME, MANAGED_BY, MANAGER, REQUEST_TIMEOUT, ClusterError, connect


# 选择器尽可能按应用名过滤，避免把其他应用的变更推给当前页面。
# 详情页需要额外观察 Service、Pod 和相关事件。
# 应用事件以 Pod 类型过滤，页面查询时再限定属于当前应用的 Pod。
# 只有商品页面需要刷新网页压测 Job。
# Job 的变化通知与资源状态分开，避免启动压测时频繁刷新整个表单。
def _watch_sources(name: str, detail: bool):
    named = {"field_selector": f"metadata.name={name}"}
    # HPA 和 Deployment 都要观察，两个控制器状态可能间隔更新。
    # 状态变更使用同一种通知，前端会在同一请求中刷新所有状态区域。
    # 页面表单本身由初始 HTML 渲染，不被 Watch 数据直接替换。
    sources = [
        ("status", "apps", "list_namespaced_deployment", named),
        ("status", "autoscaling", "list_namespaced_horizontal_pod_autoscaler", named),
    ]
    if detail:
        sources.extend([
            # 详情订阅 Pod 的应用标签，减少其他应用造成的刷新。
            # Service 的名字与应用名一致，可使用 field selector 单独观察。
            ("status", "core", "list_namespaced_service", named),
            ("status", "core", "list_namespaced_pod",
             {"label_selector": f"{MANAGED_BY}={MANAGER},{APP_NAME}={name}"}),
            ("status", "core", "list_namespaced_event", {"field_selector": "involvedObject.kind=Pod"}),
        ])
    if name == PRODUCT_NAME:
        sources.append(("load", "batch", "list_namespaced_job", {"field_selector": f"metadata.name={JOB_NAME}"}))
    return sources


# Watch 从一次 List 的 resourceVersion 开始，衔接当前快照和后续事件。
# 初始快照同时触发一次刷新，使浏览器从最新状态起步。
# 收到 Kubernetes bookmark 时更新游标，避免重连回放过多历史。
# Watch 分段使用有限超时，即使对象长期没有变化也能检查停止信号。
# 发生异常后重新执行 List，适用于服务端压缩旧 resourceVersion 的情况。
# ADDED、MODIFIED 和 DELETED 都可能改变应用页面上的状态。
# Watch 成功退出时关闭生成器，释放本次 HTTP 响应。
# 失败后延迟一次重试，避免集群暂时不可达时形成忙循环。
def _watch_changes(observer, group, method, selectors, stopped, notify):
    while not stopped.is_set():
        try:
            with connect() as resources:
                # 从限量 List 的元数据读取游标，无需把完整集合交给浏览器。
                # 本轮 List 和接续的 Watch 复用同一客户端，异常后才重新连接。
                # 每轮刷新监听的对象类型和筛选器保持一致。
                list_objects = getattr(getattr(resources, group), method)
                snapshot = list_objects(resources.namespace, limit=1, _request_timeout=REQUEST_TIMEOUT, **selectors)
                version = snapshot.metadata.resource_version
                notify(True)
                while not stopped.is_set():
                    events = observer.stream(
                        list_objects, resources.namespace, resource_version=version,
                        allow_watch_bookmarks=True, timeout_seconds=15, _request_timeout=(3, 20), **selectors,
                    # 已完成的 Watch 可以从最近见过的游标续接。
                    # 设置读取超时让长连接遇到断网也能回到外层重连逻辑。
                    # 断开过程中收到的对象事件会先检查全局停止信号。
                    )
                    try:
                        for event in events:
                            if stopped.is_set():
                                # 如果用户退出页面，先停止继续读取流事件。
                                # 在 finally 关闭生成器，释放现有响应和底层连接。
                                break
                            if event and event["type"] in {"ADDED", "MODIFIED", "DELETED"}:
                                notify(True)
                    finally:
                        events.close()
                    version = observer.resource_version or version
        except (ClusterError, *API_ERRORS):
            # Relist after a failed watch, including when its resource version has expired.
            if not stopped.is_set():
                notify(False)
                stopped.wait(2)


# 每条 Watch 有独立健康状态。
# pending 只记录通知类别，浏览器重新读取时会得到完整数据。
# 由一个 SSE 连接复用状态和负载通知，避免额外连接。
# 事件循环上的 Event 和 set 保持线程隔离。
async def app_events(name: str, detail: bool):
    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    stopped = Event()
    pending = set()
    sources = _watch_sources(name, detail)
    health: list[bool | None] = [None] * len(sources)
    observers = []

    # 健康状态变化单独发连接事件，提供页面可见的连接提示。
    # 同一类通知短时间内合并，避免 Pod 滚动时多次刷新同一个区域。
    # 存活的 Watch 即使没有对象改变，也能持续保留连接状态。
    def receive(index: int, channel: str, connected: bool):
        if connected:
            pending.add(channel)
        if health[index] != connected:
            health[index] = connected
            pending.add("connection")
        if pending:
            wake.set()

    # 工作线程通过 call_soon_threadsafe 将状态送到事件循环。
    # 浏览器关闭后收到最后一个通知时，不允许再唤醒已关闭的循环。
    def notify(index: int, channel: str, connected: bool):
        if not stopped.is_set():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(receive, index, channel, connected)

    # 从每个来源启动独立 Watch，从 Pod 变化到 Job 状态都可及时反馈。
    # 短延时窗口用于聚合来自同一次伸缩的多个更新。
    # 空闲时发送注释心跳，保持客户端流存活。
    # retry 声明 EventSource 断线后再次请求的延迟。
    # connected 只在所有来源均完成首次连接后显示。
    try:
        for index, (channel, group, method, selectors) in enumerate(sources):
            observer = watch.Watch()
            observers.append(observer)
            Thread(target=_watch_changes, args=(
                observer, group, method, selectors, stopped,
                lambda connected, i=index, c=channel: notify(i, c, connected),
            # 连接建立后先发 SSE 控制帧，使 EventSource 配置重试节奏。
            # 观察者首次读到快照时发送相应状态更新。
            # pending 先复制后清空，后续线程回调可以安排下一轮合并。
            ), daemon=True).start()

        yield "retry: 2000\n: connected\n\n"
        while True:
            try:
                await asyncio.wait_for(wake.wait(), timeout=12)
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            await asyncio.sleep(0.1)
            # 连接状态与业务事件共用一个流但具有不同的事件名。
            # 任一来源重连时显示重连提示，其他来源仍可继续触发刷新。
            # 浏览器也可通过手动刷新走同一页面的数据读取路径。
            events = sorted(pending)
            pending.clear()
            wake.clear()
            for event in events:
                data = "changed"
                if event == "connection":
                    data = "retrying" if False in health else "connected" if all(health) else "connecting"
                yield f"event: {event}\ndata: {data}\n\n"
    # 客户端断开或平台停止时通知线程退出。
    # 各 Watch 的流超时提供最终关闭路径，即使尚未收到新事件。
    finally:
        stopped.set()
        for observer in observers:
            observer.stop()
