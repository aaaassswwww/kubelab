# 本机访问按 Service 走 kubectl 转发。
# 平台连接 Kubernetes API 读取应用信息，kubectl 负责建立实际 TCP 通道。
# 只监听本机回环地址，使本机浏览器能访问所选服务。
# 商品和库存的内部访问注解会在建立转发前被检查。
# 转发进程与应用身份一并记录，应用重建时不复用到旧 Pod 的连接。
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


# 这里的匹配格式来自 kubectl 的就绪输出。
# 转发只监听 IPv4 回环，正则只消费对应的监听行。
FORWARDING = re.compile(r"Forwarding from 127\.0\.0\.1:(\d+) -> \d+")


# 缺少注解的已有应用沿用本机访问行为。
# 显式 internal 对应仅集群内部访问，与服务的名称无关。
def access_mode(service: client.V1Service) -> str:
    return (service.metadata.annotations or {}).get(ACCESS_ANNOTATION, LOCAL_ACCESS)


# kubectl 可以自动选择空闲本机端口。
# 读到其监听通知后才能产生给浏览器的 URL。
# 启动错误保留末尾几行诊断，避免向用户返回不可达的端口。
# 监听成功后同一线程仍持续排空管道，防止子进程写阻塞。
# 线程退出时使用 Future 通知等待者，正常关闭与错误退出都能结束等待。
def _watch_output(process: subprocess.Popen, ready: Future) -> None:
    messages = deque(maxlen=3)
    try:
        with process.stdout as stream:
            for line in stream:
                if ready.done():
                    # 正则精确匹配 IPv4 回环地址的转发通知。
                    # 这里关心的是本机监听端口，目标端口已由 Service 查询确定。
                    # 未收到成功匹配的过程输出仍可用于定位启动错误。
                    continue
                message = line.strip()
                match = FORWARDING.fullmatch(message)
                if match:
                    ready.set_result(int(match[1]))
                elif message:
                    messages.append(message)
    # 空输出退出时需要给等待读取的请求一个明确失败结果。
    # Future 既传递成功的端口，也传递启动期诊断。
    # 只有还未通知过的进程需要在退出时补发诊断。
    finally:
        if not ready.done():
            detail = " / ".join(messages) or "kubectl 在开始监听前已退出"
            ready.set_exception(ClusterError(f"无法建立本机转发：{detail}"))


# 先礼貌终止子进程，再在短超时后强制结束。
# 关闭进程会释放本机端口以及 kubectl 到目标 Pod 的会话。
# 已退出进程仍调用 wait，避免残留的子进程状态。
def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@dataclass
# 记录 Service UID 和 resourceVersion 以识别同名重建或配置变更。
# Deployment UID 用于识别重建前后工作负载的身份差异。
# 进程一旦退出，就不再把旧 URL 返回给浏览器。
class Forward:
    process: subprocess.Popen
    port: int
    deployment_uid: str
    service_version: str
    service_uid: str
    deployment_generation: int | None = None
    deployment_replicas: int | None = None


# 注册表的键包含 kubeconfig context、命名空间和应用名。
# 锁将同一应用的连接检查和启动变成一次受控操作。
# 重复打开应用时复用正在监听的转发，减少重复的本机端口占用。
class PortForwarder:
    def __init__(self):
        self._lock = Lock()
        self._forwards: dict[tuple[str, str, str], Forward] = {}

    # 先读取并验证 Service 与 Deployment，再考虑启用端口转发。
    # Deployment 选择器和 Service 标签须共同匹配目标 Pod 模板。
    # Service 必须有单个 TCP 端口，避免将另一业务端口暴露给请求。
    # 没有就绪副本时给出可操作的提示，等待应用完成启动。
    # 检查同名 Service 的所有者 UID 可以避免误转发给重建前的对象。
    # 进程缓存按 context 分开，切换集群时不会复用其他集群的转发。
    def open(self, resources: ManagedResources, name: str) -> str:
        deployment = resources.deployment(name)
        service = resources.service(name)
        if access_mode(service) != LOCAL_ACCESS:
            raise ClusterError("该服务只允许在集群内访问。", 403)
        require_same_deployment(service, deployment)

        # 子资源的访问注解与归属必须走通用检查。
        # 普通应用与订单均使用这一入口；是否允许由 Service 自己声明。
        # 选择器验证确保 Service 指向该应用定义的 Pod 集合。
        selector = service.spec.selector or {}
        match_labels = deployment.spec.selector.match_labels or {}
        pod_labels = deployment.spec.template.metadata.labels or {}
        if not match_labels or not match_labels.items() <= selector.items() <= pod_labels.items():
            raise ClusterError("Service 的选择器与应用 Deployment 不符。", 409)
        ports = service.spec.ports or []
        if len(ports) != 1 or ports[0].protocol not in (None, "TCP"):
            # 单端口约束让默认浏览器 URL 有唯一目标。
            # 就绪检查要在启动 kubectl 前执行，避免建立一个后端尚不可用的监听。
            # 只要 Deployment 尚无就绪副本，就向用户返回业务冲突状态。
            raise ClusterError("本机访问要求 Service 配置一个 TCP 端口。", 409)
        if not deployment.status or not deployment.status.ready_replicas:
            raise ClusterError("应用暂无就绪副本，请在 Pod 就绪后重试。", 409)

        key = (resources.context, resources.namespace, name)
        generation = getattr(deployment.metadata, "generation", None)
        replicas = getattr(deployment.spec, "replicas", None)
        with self._lock:
            # 锁内先丢弃已经退出的进程缓存。
            # Service 版本变化时重新转发，以应用最新端口和后端配置。
            # Deployment 或 Service 若被重建，即使名字相同也需要新的会话。
            # 滚动更新或伸缩会替换后端 Pod，旧转发可能仍指向已退出的 Pod。
            # generation 和期望副本数变化时重建转发，保证入口跟随新版本。
            # 新的连接在交给浏览器前写入缓存，可供下一次打开复用。
            self._forwards = {key: value for key, value in self._forwards.items() if value.process.poll() is None}
            forward = self._forwards.get(key)
            if forward and (
                forward.deployment_uid != deployment.metadata.uid
                or forward.service_uid != service.metadata.uid
                # 过期转发必须先停止，再启动目标已更新的进程。
                # 连接表也会在调用 close 时整体清空。
                or forward.service_version != service.metadata.resource_version
                or forward.deployment_generation != generation
                or forward.deployment_replicas != replicas
            ):
                _stop(forward.process)
                del self._forwards[key]
                forward = None
            if not forward:
                forward = self._start(resources, deployment, service, ports[0].port)
                self._forwards[key] = forward
            return f"http://127.0.0.1:{forward.port}/"

    # 传入明确的 Kubernetes context 和命名空间，禁止依赖 shell 默认值。
    # 让 kubectl 分配本机端口，库代码无需先选端口再承担竞争窗口。
    # 目标是同一 Service；kubectl 负责挑选可以转发的后端 Pod。
    # 子进程直接接收参数数组，用户选择的对象名不会被 shell 展开。
    # 启动等待有边界，错误分两层反馈为命令缺失或连接没有建立。
    # 失败路径关闭半启动的子进程，避免后续重试残留孤儿转发。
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
        # 二进制缺失和系统启动错误需要区别处理。
        # 读取 stdout 的线程等待可用端口，不占用 Web 请求线程读取整个长连接。
        # 启动成功后还检查进程是否立即退出，减少返回不可用地址的机会。
        except FileNotFoundError as error:
            raise ClusterError("找不到 kubectl，请安装并将它加入 PATH。") from error
        except OSError as error:
            raise ClusterError(f"无法启动 kubectl：{error.strerror}") from error

        # 线程在应用退出时不会单独阻止进程关闭。
        # 终止转发子进程也会让其输出流退出。
        ready = Future()
        Thread(target=_watch_output, args=(process, ready), daemon=True).start()
        try:
            local_port = ready.result(timeout=8)
            if process.poll() is not None:
                raise ClusterError("端口转发已退出，请重试。")
        except TimeoutError as error:
            # 转发启动超时时停止进程，使下次打开可以重新建立。
            # 进程自己的启动错误会保留经管道读到的末尾诊断。
            # 只有握手和存活检查成功的进程才加入复用缓存。
            _stop(process)
            raise ClusterError("建立端口转发超时，请检查集群和 Pod 状态后重试。") from error
        except ClusterError:
            _stop(process)
            raise

        return Forward(
            process, local_port, deployment.metadata.uid, service.metadata.resource_version, service.metadata.uid,
            getattr(deployment.metadata, "generation", None), getattr(deployment.spec, "replicas", None),
        )

    # 平台的 lifespan 在退出时关闭全部本机转发。
    # 清理与端口分配使用同一把锁，避免并发退出时产生悬挂进程。
    def close(self) -> None:
        with self._lock:
            for forward in self._forwards.values():
                _stop(forward.process)
            self._forwards.clear()
