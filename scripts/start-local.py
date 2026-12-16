"""Start the local Minikube demo and run the KubeLab platform in the foreground."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import venv


ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT / "platform"
# 按脚本位置定位平台和商城目录，允许从任意目录调用。
# 采样间隔与默认的 50 秒压测配套。
METRICS = "deployment/metrics-server"
RESOLUTION = "--metric-resolution=15s"
OBSERVABILITY = ROOT / "scripts" / "start-observability.py"


# 首先打印实际命令以便复现失败步骤。
# 需要解析的 JSON 用捕获模式，其余任务持续展示工具输出。
# 外部命令传参保留路径分隔和空格边界。
# 命令出错时由启动主流程打印具体的执行失败。
def run(command: list[str], *, capture: bool = False, **kwargs) -> str:
    print(f"\n> {shlex.join(command)}", flush=True)
    result = subprocess.run(command, check=True, text=True, capture_output=capture, **kwargs)
    return result.stdout or ""


# 先读取指标服务的原有参数，以保留插件所需的网络和认证配置。
# 补丁只更新 metrics-server 容器的 args。
# Deployment 完成滚动后等待聚合 API 可用。
# 这里准备的是用于 HPA 的 Metrics Server。
# Prometheus 的历史数据采集另走监控部署流程。
# 等待 metrics.k8s.io API 可用可以避免平台一开始读到空指标。
def configure_metrics(kubectl: list[str]) -> None:
    system = [*kubectl, "-n", "kube-system"]
    deployment = json.loads(run([*system, "get", METRICS, "-o", "json"], capture=True))
    container = next(
        # 配置读取自实际指标服务 Deployment。
        # 保留现有容器的入参，以兼容插件版本的附加选项。
        item for item in deployment["spec"]["template"]["spec"]["containers"]
        if item["name"] == "metrics-server"
    )
    previous = container.get("args") or []
    args = []
    # 兼容两种参数拼写，以免留下两条不同的采样设置。
    # 规范化后追加唯一的 15 秒采样参数。
    remaining = iter(previous)
    for arg in remaining:
        if arg == "--metric-resolution":
            next(remaining, None)
        elif not arg.startswith("--metric-resolution="):
            args.append(arg)
    args.append(RESOLUTION)
    if not (previous.count(RESOLUTION) == 1 and len(previous) == len(args)):
        # 比较现有参数可避免不必要的指标服务滚动更新。
        # 插件在控制器回报 API 可用后才能支持 HPA 资源指标。
        # 两个阶段都有确定的等待期限，启动失败时可以读取命令输出。
        patch = {"spec": {"template": {"spec": {
            "containers": [{"name": container["name"], "args": args}],
        }}}}
        run([*system, "patch", METRICS, "--type=strategic", "-p", json.dumps(patch)])
    run([*system, "rollout", "status", METRICS, "--timeout=180s"])
    run([*kubectl, "wait", "--for=condition=Available", "apiservice/v1beta1.metrics.k8s.io", "--timeout=120s"])


# 实际运行 profile 与平台指定的 KUBELAB_KUBE_CONTEXT 一致。
# 保留用户原 kubectl 当前上下文。
# 镜像构建到 Minikube 内部，商城可以直接使用本地标签。
# 监控组件由独立脚本部署，跳过参数用于离线环境。
def start(profile: str, port: int, driver: str | None, skip_observability: bool) -> None:
    minikube = ["minikube", "-p", profile]
    kubectl = ["kubectl", "--context", profile]
    driver_args = [f"--driver={driver}"] if driver else []
    # 把 Minikube 准备、指标配置和镜像构建按依赖顺序串联。
    # 指标插件安装后读取实际 Deployment 来完成采样配置。
    # 默认镜像标签与商城组件的配置保持一致。
    run([*minikube, "start", "--keep-context", *driver_args])
    run([*minikube, "addons", "enable", "metrics-server"])
    configure_metrics(kubectl)
    # 指标服务可用后，再运行依赖同一集群的三次镜像构建。
    # 依次为不同服务构建其约定标签。
    for service in ("product", "inventory", "order"):
        run([*minikube, "image", "build", "-t", f"kubelab/store-{service}:dev",
             str(ROOT / "examples" / "store" / service)])

    # 监控组件与商城的核心启动条件独立。
    # 保留终端诊断，并向本次启动的监控页面传递受限长度的错误。
    # 一次后续成功启动会清空上次启动环境里的诊断。
    # 支持显式跳过监控安装，例如已在另一个终端完成部署。
    # 失败诊断供本次启动使用，新的启动会重新判断状态。
    monitoring_error = ""
    if not skip_observability:
        try:
            # 只捕获可选监控部署的子进程输出，以便在后台进程环境中带上诊断。
            # 集群启动和镜像构建继续实时打印原命令输出。
            output = run([sys.executable, str(OBSERVABILITY), "--context", profile, "--deploy-only"], capture=True)
            if output:
                print(output, end="", flush=True)
        except (OSError, subprocess.SubprocessError) as error:
            if isinstance(error, subprocess.CalledProcessError) and error.stdout:
                print(error.stdout, end="", flush=True)
            # 优先呈现部署工具给出的 stderr。
            # 子进程还未启动时改用系统错误信息。
            # 完整诊断写入终端，页面保留末尾的错误详情。
            detail = (getattr(error, "stderr", None) or str(error)).strip()
            monitoring_error = detail[-1000:]
            print(f"监控组件部署未完成，继续启动 KubeLab。\n{detail}", file=sys.stderr, flush=True)

    # Windows 和 POSIX 的虚拟环境解释器位于不同路径。
    # 已有环境会复用，并读取当前仓库的依赖声明。
    # 服务器以前台运行，Ctrl+C 可关闭平台进程。
    # 兼容已准备好依赖的演示环境和首次运行。
    # 前面的监控异常不影响解释器和平台依赖设置。
    environment = PLATFORM / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(environment)
    run([str(python), "-m", "pip", "install", "-r", "requirements.txt"], cwd=PLATFORM)
    # 根据运行平台选择正确的环境内 Python。
    # 依赖安装和 Uvicorn 共用这个解释器以及平台工作目录。
    # KUBELAB_KUBE_CONTEXT 传给后台进程，避免使用现有项目的默认上下文。
    print(f"\nKubeLab → http://127.0.0.1:{port}/", flush=True)
    if not skip_observability:
        print(
            f"Grafana 看板 → 在另一个终端运行 python scripts/start-observability.py --context {profile}",
            flush=True,
        )
    run(
        [str(python), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=PLATFORM, env={
            **os.environ, "KUBELAB_KUBE_CONTEXT": profile,
            "KUBELAB_OBSERVABILITY_STARTUP_ERROR": monitoring_error,
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="kubelab-local", help="Minikube profile and kubeconfig context")
    parser.add_argument("--port", type=int, default=8000, help="Local HTTP port")
    # 启动器暴露本机端口、集群 profile 与虚拟化驱动参数。
    # 默认值适合新演示环境，其他端口可避开已启动实例。
    parser.add_argument("--driver", help="Minikube driver, e.g. docker")
    parser.add_argument(
        "--skip-observability", action="store_true",
        help="Skip deploying Prometheus and Grafana",
    )
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        parser.error("Python 3.12 or newer is required")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    for command in ("minikube", "kubectl"):
        # 平台需要兼容的 Python 版本才能正常加载依赖。
        # 启动器提前输出版本提示，方便使用者找到正确解释器。
        if shutil.which(command) is None:
            parser.error(f"{command} was not found on PATH")

    # 脚本检查 minikube 和 kubectl 是否可从 PATH 查找。
    # 只有依赖满足才会尝试启动 Docker 或本地 Kubernetes 集群。
    try:
        start(args.profile, args.port, args.driver, args.skip_observability)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr.strip(), file=sys.stderr)
        # 保留 subprocess 的 stderr，有助于识别插件或镜像构建失败。
        # 失败返回非零退出码，调用脚本可以判断是否启动成功。
        print(f"KubeLab could not start: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
