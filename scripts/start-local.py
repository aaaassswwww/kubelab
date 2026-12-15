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
METRICS = "deployment/metrics-server"
RESOLUTION = "--metric-resolution=15s"


def run(command: list[str], *, capture: bool = False, **kwargs) -> str:
    print(f"\n> {shlex.join(command)}", flush=True)
    result = subprocess.run(command, check=True, text=True, capture_output=capture, **kwargs)
    return result.stdout or ""


def configure_metrics(kubectl: list[str]) -> None:
    system = [*kubectl, "-n", "kube-system"]
    deployment = json.loads(run([*system, "get", METRICS, "-o", "json"], capture=True))
    container = next(
        item for item in deployment["spec"]["template"]["spec"]["containers"]
        if item["name"] == "metrics-server"
    )
    previous = container.get("args") or []
    args = []
    remaining = iter(previous)
    for arg in remaining:
        if arg == "--metric-resolution":
            next(remaining, None)
        elif not arg.startswith("--metric-resolution="):
            args.append(arg)
    args.append(RESOLUTION)
    if not (previous.count(RESOLUTION) == 1 and len(previous) == len(args)):
        patch = {"spec": {"template": {"spec": {
            "containers": [{"name": container["name"], "args": args}],
        }}}}
        run([*system, "patch", METRICS, "--type=strategic", "-p", json.dumps(patch)])
    run([*system, "rollout", "status", METRICS, "--timeout=180s"])
    run([*kubectl, "wait", "--for=condition=Available", "apiservice/v1beta1.metrics.k8s.io", "--timeout=120s"])


def start(profile: str, port: int, driver: str | None) -> None:
    minikube = ["minikube", "-p", profile]
    kubectl = ["kubectl", "--context", profile]
    driver_args = [f"--driver={driver}"] if driver else []
    run([*minikube, "start", "--keep-context", *driver_args])
    run([*minikube, "addons", "enable", "metrics-server"])
    configure_metrics(kubectl)
    for service in ("product", "inventory", "order"):
        run([*minikube, "image", "build", "-t", f"kubelab/store-{service}:dev",
             str(ROOT / "examples" / "store" / service)])

    environment = PLATFORM / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(environment)
    run([str(python), "-m", "pip", "install", "-r", "requirements.txt"], cwd=PLATFORM)
    print(f"\nKubeLab → http://127.0.0.1:{port}/", flush=True)
    run(
        [str(python), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=PLATFORM, env={**os.environ, "KUBELAB_KUBE_CONTEXT": profile},
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="kubelab-local", help="Minikube profile and kubeconfig context")
    parser.add_argument("--port", type=int, default=8000, help="Local HTTP port")
    parser.add_argument("--driver", help="Minikube driver, e.g. docker")
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        parser.error("Python 3.12 or newer is required")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    for command in ("minikube", "kubectl"):
        if shutil.which(command) is None:
            parser.error(f"{command} was not found on PATH")

    try:
        start(args.profile, args.port, args.driver)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr.strip(), file=sys.stderr)
        print(f"KubeLab could not start: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
