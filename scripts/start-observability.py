"""Deploy Prometheus and Grafana and open local port forwards."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time


# 由脚本位置定位 Kustomize 目录，可从仓库外调用脚本。
# kubectl 使用完整目录路径，Windows 下也可按一个参数传递。
ROOT = Path(__file__).resolve().parent.parent
KUSTOMIZATION = ROOT / "observability"
# 等待和端口转发都指向清单所在的监控命名空间。
# 两个组件分别拥有唯一的本机和集群服务端口设置。
NAMESPACE = "monitoring"
DEPLOYMENTS = ("prometheus", "grafana")
# 服务名、本机默认端口与 Service 端口在监控清单中保持一致。
FORWARD_SERVICES = {
    "grafana": 3000,
    "prometheus": 9090,
}


# 终端保留实际 kubectl 命令和其诊断输出。
# 子命令返回失败时终止当前部署流程，调用方可显示详细原因。
def run(command: list[str], **kwargs) -> None:
    print(f"\n> {shlex.join(command)}", flush=True)
    subprocess.run(command, check=True, **kwargs)


# 应用 Kustomize 清单并等待两个 Deployment 可用。
# 配置变更会生成新的 ConfigMap 名称，滚动等待确保新配置已经加载。
# 先提交 namespace、RBAC、配置和工作负载，随后等待 Deployment。
# 重复应用相同清单可继续使用已有可用组件。
# 原生滚动状态用于确认监控进程已加载新配置。
def deploy(kubectl: list[str]) -> None:
    run([*kubectl, "apply", "-k", str(KUSTOMIZATION)])
    # 两个 Deployment 分别等待，失败信息可以定位到具体组件。
    # 有限等待时间使外层启动器可以降级启动核心应用。
    for deployment in DEPLOYMENTS:
        run([
            *kubectl, "-n", NAMESPACE, "rollout", "status",
            f"deployment/{deployment}", "--timeout=180s",
        ])


# 启动 kubectl 端口转发，只监听本机回环地址。
# 返回的子进程在退出时需要统一终止，避免遗留后台转发。
# 使用 Service 作为目标，生效后由 kubectl 选择后端 Pod。
# 随机更新替换后端时，本地转发会随子进程的实际状态结束。
# 服务端口由清单决定，本机端口可以调整来解决占用冲突。
# 关闭 stdin 可以使脚本的标准输入留给前台主进程。
# 本机端口由用户指定后，线上 Kubernetes Service 端口保持固定。
def _start_forward(kubectl: list[str], service: str, local_port: int) -> subprocess.Popen:
    target_port = FORWARD_SERVICES[service]
    return subprocess.Popen(
        [
            *kubectl, "-n", NAMESPACE, "port-forward", "--address=127.0.0.1",
            f"service/{service}", f"{local_port}:{target_port}",
        ],
        stdin=subprocess.DEVNULL,
    )


# 正常关闭先向转发进程发送终止信号。
# 超时后结束残留进程以释放刚建立的本机端口。
# 已经退出的进程仍执行 wait，完成对子进程的回收。
def _stop_forward(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


# 两个转发放在同一前台脚本生命周期内。
# 成功启动一个、失败启动另一个时，清理范围包含已启动进程。
# 地址打印到终端，供使用者打开监控页。
def serve_forwards(kubectl: list[str], grafana_port: int, prometheus_port: int) -> int:
    # 端口映射与脚本打印的地址共享一组参数。
    # 启动时依次建立进程以保留各组件实际的日志输出。
    ports = {"grafana": grafana_port, "prometheus": prometheus_port}
    processes: dict[str, subprocess.Popen] = {}
    try:
        for service in ("grafana", "prometheus"):
            processes[service] = _start_forward(kubectl, service, ports[service])
        print(f"\nGrafana → http://127.0.0.1:{grafana_port}/", flush=True)
        print(f"Prometheus → http://127.0.0.1:{prometheus_port}/", flush=True)
        print("按 Ctrl+C 结束端口转发。", flush=True)
        # 任一转发退出都可能意味着端口占用或连接中断。
        # 任一个进程退出便能让前台脚本结束等待。
        # 轮询间隔只用于察看进程，不改变 Prometheus 采集频率。
        # 保留失败组件的名字，便于判断本机端口或服务连接问题。
        while all(process.poll() is None for process in processes.values()):
            time.sleep(0.5)
        # 检查已观测到的转发退出码，区分正常结束与失败。
        # 其余仍活跃的进程由 finally 一并回收。
        failed = [name for name, process in processes.items() if process.returncode not in (0, None)]
        if failed:
            print(f"端口转发已退出：{', '.join(failed)}", file=sys.stderr)
            return 1
        return 0
    except KeyboardInterrupt:
        return 130
    # 前台中断和任一转发异常都会清理本轮进程。
    # 此前未启动的组件不会参与终止流程。
    finally:
        for process in processes.values():
            _stop_forward(process)


# 使用者可以选择仅应用清单或同时建立本机转发。
# 脚本默认连接平台所用的 context，显式参数则覆盖该值。
# 监控口令和业务容器镜像由清单管理，与转发参数不同。
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--context",
        default=os.getenv("KUBELAB_KUBE_CONTEXT", "minikube"),
        help="Kubernetes context (default: KUBELAB_KUBE_CONTEXT or minikube)",
    )
    parser.add_argument(
        "--deploy-only", action="store_true",
        help="Apply the observability manifests and exit without port forwarding",
    )
    parser.add_argument("--grafana-port", type=int, default=3000, help="Local Grafana port")
    parser.add_argument("--prometheus-port", type=int, default=9090, help="Local Prometheus port")
    # 本机端口应落在有效 TCP 范围内。
    # 两条转发需要不同的监听端口，调整任何一个即可避让冲突。
    args = parser.parse_args()
    for name in ("grafana_port", "prometheus_port"):
        port = getattr(args, name)
        if not 1 <= port <= 65535:
            parser.error(f"--{name.replace('_', '-')} must be between 1 and 65535")
    if args.grafana_port == args.prometheus_port:
        parser.error("--grafana-port and --prometheus-port must be different")
    if shutil.which("kubectl") is None:
        parser.error("kubectl was not found on PATH")

    # 每次集群写入及转发都带上同一个已选择的 context。
    # 因此临时切换 kubectl 默认上下文不会使脚本接触其他集群。
    kubectl = ["kubectl", "--context", args.context]
    try:
        deploy(kubectl)
        # 一键启动器使用这个模式，避免为部署监控启动长时间运行的转发。
        # 开发者可以另外打开终端手工启动前台转发。
        if args.deploy_only:
            print("\nPrometheus 和 Grafana 已部署到 monitoring 命名空间。", flush=True)
            return 0
        return serve_forwards(kubectl, args.grafana_port, args.prometheus_port)
    except KeyboardInterrupt:
        return 130
    # 失败以非零码结束，供外层启动命令判断是否需要降级。
    # stderr 会给单独运行脚本的使用者保留执行诊断。
    except (OSError, subprocess.SubprocessError) as error:
        print(f"监控组件启动失败：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
