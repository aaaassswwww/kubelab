import asyncio
from contextlib import suppress
from threading import Event, Thread

from kubernetes import watch

from app.automation.load import JOB_NAME
from app.automation.store import PRODUCT_NAME
from app.cluster.resources import API_ERRORS, APP_NAME, MANAGED_BY, MANAGER, REQUEST_TIMEOUT, ClusterError, connect


def _watch_sources(name: str, detail: bool):
    named = {"field_selector": f"metadata.name={name}"}
    sources = [
        ("status", "apps", "list_namespaced_deployment", named),
        ("status", "autoscaling", "list_namespaced_horizontal_pod_autoscaler", named),
    ]
    if detail:
        sources.extend([
            ("status", "core", "list_namespaced_service", named),
            ("status", "core", "list_namespaced_pod",
             {"label_selector": f"{MANAGED_BY}={MANAGER},{APP_NAME}={name}"}),
            ("status", "core", "list_namespaced_event", {"field_selector": "involvedObject.kind=Pod"}),
        ])
    if name == PRODUCT_NAME:
        sources.append(("load", "batch", "list_namespaced_job", {"field_selector": f"metadata.name={JOB_NAME}"}))
    return sources


def _watch_changes(observer, group, method, selectors, stopped, notify):
    while not stopped.is_set():
        try:
            with connect() as resources:
                list_objects = getattr(getattr(resources, group), method)
                snapshot = list_objects(resources.namespace, limit=1, _request_timeout=REQUEST_TIMEOUT, **selectors)
                version = snapshot.metadata.resource_version
                notify(True)
                while not stopped.is_set():
                    events = observer.stream(
                        list_objects, resources.namespace, resource_version=version,
                        allow_watch_bookmarks=True, timeout_seconds=15, _request_timeout=(3, 20), **selectors,
                    )
                    try:
                        for event in events:
                            if stopped.is_set():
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


async def app_events(name: str, detail: bool):
    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    stopped = Event()
    pending = set()
    sources = _watch_sources(name, detail)
    health: list[bool | None] = [None] * len(sources)
    observers = []

    def receive(index: int, channel: str, connected: bool):
        if connected:
            pending.add(channel)
        if health[index] != connected:
            health[index] = connected
            pending.add("connection")
        if pending:
            wake.set()

    def notify(index: int, channel: str, connected: bool):
        if not stopped.is_set():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(receive, index, channel, connected)

    try:
        for index, (channel, group, method, selectors) in enumerate(sources):
            observer = watch.Watch()
            observers.append(observer)
            Thread(target=_watch_changes, args=(
                observer, group, method, selectors, stopped,
                lambda connected, i=index, c=channel: notify(i, c, connected),
            ), daemon=True).start()

        yield "retry: 2000\n: connected\n\n"
        while True:
            try:
                await asyncio.wait_for(wake.wait(), timeout=12)
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            await asyncio.sleep(0.1)
            events = sorted(pending)
            pending.clear()
            wake.clear()
            for event in events:
                data = "changed"
                if event == "connection":
                    data = "retrying" if False in health else "connected" if all(health) else "connecting"
                yield f"event: {event}\ndata: {data}\n\n"
    finally:
        stopped.set()
        for observer in observers:
            observer.stop()
