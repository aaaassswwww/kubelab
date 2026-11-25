from collections import deque
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass
import re
import subprocess
from threading import Lock, Thread

from kubernetes import client

from app.cluster.resources import (
    ACCESS_ANNOTATION,
    LOCAL_ACCESS,
    ClusterError,
    ManagedResources,
    require_same_deployment,
)


FORWARDING = re.compile(r"Forwarding from 127\.0\.0\.1:(\d+) -> \d+")


def access_mode(service: client.V1Service) -> str:
    return (service.metadata.annotations or {}).get(ACCESS_ANNOTATION, LOCAL_ACCESS)


def _watch_output(process: subprocess.Popen, ready: Future) -> None:
    messages = deque(maxlen=3)
    try:
        with process.stdout as stream:
            for line in stream:
                if ready.done():
                    continue
                message = line.strip()
                match = FORWARDING.fullmatch(message)
                if match:
                    ready.set_result(int(match[1]))
                elif message:
                    messages.append(message)
    finally:
        if not ready.done():
            detail = " / ".join(messages) or "kubectl 在开始监听前已退出"
            ready.set_exception(ClusterError(f"无法建立本机转发：{detail}"))


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@dataclass
class Forward:
    process: subprocess.Popen
    port: int
    deployment_uid: str
    service_version: str
    service_uid: str


class PortForwarder:
    def __init__(self):
        self._lock = Lock()
        self._forwards: dict[tuple[str, str, str], Forward] = {}

    def open(self, resources: ManagedResources, name: str) -> str:
        deployment = resources.deployment(name)
        service = resources.service(name)
        if access_mode(service) != LOCAL_ACCESS:
            raise ClusterError("该服务只允许在集群内访问。", 403)
        require_same_deployment(service, deployment)

        selector = service.spec.selector or {}
        match_labels = deployment.spec.selector.match_labels or {}
        pod_labels = deployment.spec.template.metadata.labels or {}
        if not match_labels or not match_labels.items() <= selector.items() <= pod_labels.items():
            raise ClusterError("Service 的选择器与应用 Deployment 不符。", 409)
        ports = service.spec.ports or []
        if len(ports) != 1 or ports[0].protocol not in (None, "TCP"):
            raise ClusterError("本机访问要求 Service 配置一个 TCP 端口。", 409)
        if not deployment.status or not deployment.status.ready_replicas:
            raise ClusterError("应用暂无就绪副本，请在 Pod 就绪后重试。", 409)

        key = (resources.context, resources.namespace, name)
        with self._lock:
            self._forwards = {key: value for key, value in self._forwards.items() if value.process.poll() is None}
            forward = self._forwards.get(key)
            if forward and (
                forward.deployment_uid != deployment.metadata.uid
                or forward.service_uid != service.metadata.uid
                or forward.service_version != service.metadata.resource_version
            ):
                _stop(forward.process)
                del self._forwards[key]
                forward = None
            if not forward:
                forward = self._start(resources, deployment, service, ports[0].port)
                self._forwards[key] = forward
            return f"http://127.0.0.1:{forward.port}/"

    def _start(self, resources, deployment, service, port: int) -> Forward:
        try:
            process = subprocess.Popen(
                [
                    "kubectl", f"--context={resources.context}", f"--namespace={resources.namespace}",
                    "port-forward", "--address=127.0.0.1", "--pod-running-timeout=5s",
                    f"service/{service.metadata.name}", f":{port}",
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
        except FileNotFoundError as error:
            raise ClusterError("找不到 kubectl，请安装并将它加入 PATH。") from error
        except OSError as error:
            raise ClusterError(f"无法启动 kubectl：{error.strerror}") from error

        ready = Future()
        Thread(target=_watch_output, args=(process, ready), daemon=True).start()
        try:
            local_port = ready.result(timeout=8)
            if process.poll() is not None:
                raise ClusterError("端口转发已退出，请重试。")
        except TimeoutError as error:
            _stop(process)
            raise ClusterError("建立端口转发超时，请检查集群和 Pod 状态后重试。") from error
        except ClusterError:
            _stop(process)
            raise

        return Forward(process, local_port, deployment.metadata.uid, service.metadata.resource_version, service.metadata.uid)

    def close(self) -> None:
        with self._lock:
            for forward in self._forwards.values():
                _stop(forward.process)
            self._forwards.clear()
