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


ROOT = Path(__file__).resolve().parent.parent
KUSTOMIZATION = ROOT / "observability"
NAMESPACE = "monitoring"
DEPLOYMENTS = ("prometheus", "grafana")
# 服务名、本机默认端口与 Service 端口在监控清单中保持一致。
FORWARD_SERVICES = {
    "grafana": 3000,
    "prometheus": 9090,
}


def run(command: list[str], **kwargs) -> None:
    print(f"\n> {shlex.join(command)}", flush=True)
    subprocess.run(command, check=True, **kwargs)


# 应用 Kustomize 清单并等待两个 Deployment 可用。
# 配置变更会生成新的 ConfigMap 名称，滚动等待确保新配置已经加载。
def deploy(kubectl: list[str]) -> None:
    run([*kubectl, "apply", "-k", str(KUSTOMIZATION)])
    for deployment in DEPLOYMENTS:
        run([
            *kubectl, "-n", NAMESPACE, "rollout", "status",
            f"deployment/{deployment}", "--timeout=180s",
        ])


# 启动 kubectl 端口转发，只监听本机回环地址。
# 返回的子进程在退出时需要统一终止，避免遗留后台转发。
def _start_forward(kubectl: list[str], service: str, local_port: int) -> subprocess.Popen:
    target_port = FORWARD_SERVICES[service]
    return subprocess.Popen(
        [
            *kubectl, "-n", NAMESPACE, "port-forward", "--address=127.0.0.1",
            f"service/{service}", f"{local_port}:{target_port}",
        ],
        stdin=subprocess.DEVNULL,
    )


def _stop_forward(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def serve_forwards(kubectl: list[str], grafana_port: int, prometheus_port: int) -> int:
    ports = {"grafana": grafana_port, "prometheus": prometheus_port}
    processes: dict[str, subprocess.Popen] = {}
    try:
        for service in ("grafana", "prometheus"):
            processes[service] = _start_forward(kubectl, service, ports[service])
        print(f"\nGrafana → http://127.0.0.1:{grafana_port}/", flush=True)
        print(f"Prometheus → http://127.0.0.1:{prometheus_port}/", flush=True)
        print("按 Ctrl+C 结束端口转发。", flush=True)
        # 任一转发退出都可能意味着端口占用或连接中断。
        while all(process.poll() is None for process in processes.values()):
            time.sleep(0.5)
        failed = [name for name, process in processes.items() if process.returncode not in (0, None)]
        if failed:
            print(f"端口转发已退出：{', '.join(failed)}", file=sys.stderr)
            return 1
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        for process in processes.values():
            _stop_forward(process)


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
    args = parser.parse_args()
    for name in ("grafana_port", "prometheus_port"):
        port = getattr(args, name)
        if not 1 <= port <= 65535:
            parser.error(f"--{name.replace('_', '-')} must be between 1 and 65535")
    if args.grafana_port == args.prometheus_port:
        parser.error("--grafana-port and --prometheus-port must be different")
    if shutil.which("kubectl") is None:
        parser.error("kubectl was not found on PATH")

    kubectl = ["kubectl", "--context", args.context]
    try:
        deploy(kubectl)
        if args.deploy_only:
            print("\nPrometheus 和 Grafana 已部署到 monitoring 命名空间。", flush=True)
            return 0
        return serve_forwards(kubectl, args.grafana_port, args.prometheus_port)
    except KeyboardInterrupt:
        return 130
    except (OSError, subprocess.SubprocessError) as error:
        print(f"监控组件启动失败：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
