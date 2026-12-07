from pathlib import Path
from uuid import uuid4

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from app.automation.store import PRODUCT_NAME, STORE_PART
from app.cluster.resources import (
    APP_NAME, PART_OF, REQUEST_TIMEOUT, ClusterError, ManagedResources,
    deployment_owner, require_same_deployment,
)


JOB_NAME = "store-product-web-load"
JOB_LABELS = {APP_NAME: "product-load", "kubelab.io/load-source": "web"}
CONCURRENCY = 16
DURATION_SECONDS = 50
WORKLOAD = Path(__file__).resolve().parents[3] / "scripts" / "product-load.py"
FINISHED = {"completed", "failed"}


def _status(job: client.V1Job | None) -> dict:
    if job is None:
        return {"phase": "idle"}
    status = job.status
    conditions = {condition.type: condition for condition in status.conditions or []
                  if condition.status == "True"} if status else {}
    detail = None
    if job.metadata.deletion_timestamp:
        phase = "stopping"
    elif "Failed" in conditions:
        phase = "failed"
        detail = conditions["Failed"].message or conditions["Failed"].reason
    elif "Complete" in conditions:
        phase = "completed"
    elif status and status.active:
        phase = "running"
    else:
        phase = "starting"
    return {"phase": phase, "uid": job.metadata.uid, "detail": detail}


class ProductLoad:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    def _job(self) -> client.V1Job | None:
        try:
            job = self.resources.batch.read_namespaced_job(
                JOB_NAME, self.resources.namespace, _request_timeout=REQUEST_TIMEOUT,
            )
        except ApiException as error:
            if error.status == 404:
                return None
            raise
        if any((job.metadata.labels or {}).get(key) != value for key, value in JOB_LABELS.items()):
            raise ClusterError("已有同名 Job，归属与 KubeLab 网页压力测试不符。", 409)
        return job

    def status(self) -> dict:
        return _status(self._job())

    def _delete(self, uid: str, propagation: str) -> None:
        try:
            self.resources.batch.delete_namespaced_job(
                JOB_NAME, self.resources.namespace,
                body=client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=uid),
                                            propagation_policy=propagation),
                _request_timeout=REQUEST_TIMEOUT,
            )
        except ApiException as error:
            if error.status != 404:
                raise

    def start(self) -> dict:
        previous = self.status()
        if previous["phase"] not in FINISHED | {"idle"}:
            return previous

        deployment = self.resources.deployment(PRODUCT_NAME)
        service = self.resources.service(PRODUCT_NAME)
        if any((item.metadata.labels or {}).get(PART_OF) != STORE_PART for item in (deployment, service)):
            raise ClusterError("请先部署 KubeLab 的商城示例。", 409)
        require_same_deployment(service, deployment)
        if not deployment.status or not deployment.status.ready_replicas:
            raise ClusterError("等待商品服务的 Pod 就绪后再开始压力测试。", 409)
        try:
            workload = WORKLOAD.read_text(encoding="utf-8")
        except OSError as error:
            raise ClusterError("找不到商品服务的负载脚本。") from error

        if previous["phase"] in FINISHED:
            self._delete(previous["uid"], "Background")
        job = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": JOB_NAME, "labels": JOB_LABELS,
                         "ownerReferences": [deployment_owner(deployment)]},
            "spec": {
                "backoffLimit": 0,
                "activeDeadlineSeconds": DURATION_SECONDS + 90,
                "ttlSecondsAfterFinished": 120,
                "template": {"spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 2,
                    "containers": [{
                        "name": "load",
                        "image": deployment.spec.template.spec.containers[0].image,
                        "imagePullPolicy": "IfNotPresent",
                        "command": ["python", "-u", "-c"],
                        "args": [workload, str(CONCURRENCY), str(DURATION_SECONDS),
                                 f"product-load-{uuid4().hex[:10]}"],
                        "resources": {"requests": {"cpu": "50m", "memory": "32Mi"},
                                      "limits": {"cpu": "1", "memory": "128Mi"}},
                    }],
                }},
            },
        }
        try:
            created = self.resources.batch.create_namespaced_job(
                self.resources.namespace, job, _request_timeout=REQUEST_TIMEOUT,
            )
        except ApiException as error:
            if error.status == 409:
                current = self.status()
                if current["phase"] != "idle":
                    return current
            raise
        return _status(created)

    def stop(self, uid: str) -> dict:
        current = self.status()
        if current["phase"] in FINISHED | {"idle", "stopping"}:
            return current
        if current["uid"] != uid:
            raise ClusterError("压力测试任务已更新，请刷新状态后再试。", 409)
        self._delete(uid, "Foreground")
        return self.status()
