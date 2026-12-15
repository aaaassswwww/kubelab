"""Kubernetes operations owned by the cluster resource module.

The HTTP layer uses plain dictionaries so the UI can consume these responses
without depending on Kubernetes client model classes.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from kubernetes.client.exceptions import ApiException

from app.cluster.resources import (
    ACCESS_ANNOTATION,
    API_ERRORS,
    APP_NAME,
    CPU_REQUEST,
    LOCAL_ACCESS,
    MANAGED_BY,
    MANAGER,
    PART_OF,
    REQUEST_TIMEOUT,
    ClusterError,
    ManagedResources,
    deployment_owner,
    managed_labels,
    require_managed,
    require_same_deployment,
)

NAME_PATTERN = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?\Z")
MEMORY_REQUEST = "64Mi"
CPU_LIMIT = "500m"
MEMORY_LIMIT = "128Mi"


@dataclass(frozen=True)
class AppSpec:
    name: str
    image: str
    container_port: int
    replicas: int = 1

    def __post_init__(self):
        if len(self.name) > 63 or not NAME_PATTERN.fullmatch(self.name):
            raise ClusterError("应用名称须为 1–63 位小写字母、数字或连字符，且首尾不能为连字符。", 422)
        if not self.image or self.image.strip() != self.image or any(char.isspace() for char in self.image):
            raise ClusterError("请填写不含空格的镜像地址。", 422)
        if type(self.container_port) is not int or not 1 <= self.container_port <= 65535:
            raise ClusterError("容器端口须为 1–65535 的整数。", 422)
        if type(self.replicas) is not int or not 1 <= self.replicas <= 2_147_483_647:
            raise ClusterError("初始副本数须为正整数。", 422)


def _condition(conditions, name: str) -> str:
    return next((item.status for item in conditions or [] if item.type == name), "Unknown")


def _pod_status(pod) -> dict:
    status = pod.status
    container_statuses = status.container_statuses or [] if status else []
    waiting = next(
        (item.state.waiting for item in container_statuses if item.state and item.state.waiting), None,
    )
    terminated = next(
        (item.state.terminated for item in container_statuses if item.state and item.state.terminated), None,
    )
    return {
        "name": pod.metadata.name,
        "app": (pod.metadata.labels or {}).get(APP_NAME),
        "node": pod.spec.node_name if pod.spec else None,
        "phase": status.phase if status else "Unknown",
        "ready": _condition(status.conditions if status else None, "Ready"),
        "restarts": sum(item.restart_count or 0 for item in container_statuses),
        "reason": (waiting.reason if waiting else None) or (terminated.reason if terminated else None)
                  or (status.reason if status else None),
        "message": (waiting.message if waiting else None) or (terminated.message if terminated else None)
                   or (status.message if status else None),
    }


def _deployment_status(deployment) -> dict:
    status = deployment.status
    containers = deployment.spec.template.spec.containers
    return {
        "name": deployment.metadata.name,
        "image": containers[0].image if containers else None,
        "desired_replicas": deployment.spec.replicas,
        "current_replicas": (status.replicas or 0) if status else 0,
        "ready_replicas": (status.ready_replicas or 0) if status else 0,
        "available_replicas": (status.available_replicas or 0) if status else 0,
        "part_of": (deployment.metadata.labels or {}).get(PART_OF),
    }


def _not_found(error: ApiException) -> bool:
    return error.status == 404


class ClusterOperations:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    def _namespace_exists(self) -> bool:
        try:
            self.resources.core.read_namespace(self.resources.namespace, _request_timeout=REQUEST_TIMEOUT)
            return True
        except ApiException as error:
            if _not_found(error):
                return False
            raise

    def nodes(self) -> list[dict]:
        nodes = self.resources.core.list_node(_request_timeout=REQUEST_TIMEOUT).items
        return [{
            "name": node.metadata.name,
            "ready": _condition(node.status.conditions if node.status else None, "Ready"),
            "unschedulable": bool(node.spec.unschedulable) if node.spec else False,
        } for node in nodes]

    def pods(self, name: str | None = None) -> list[dict]:
        if not self._namespace_exists():
            return []
        selector = f"{MANAGED_BY}={MANAGER}"
        if name:
            self.resources.deployment(name)
            selector += f",{APP_NAME}={name}"
        pods = self.resources.core.list_namespaced_pod(
            self.resources.namespace, label_selector=selector, _request_timeout=REQUEST_TIMEOUT,
        ).items
        return [_pod_status(pod) for pod in sorted(pods, key=lambda item: item.metadata.name)]

    def apps(self) -> list[dict]:
        if not self._namespace_exists():
            return []
        return [_deployment_status(item) for item in self.resources.list_deployments()]

    def overview(self, nodes: list[dict] | None = None) -> dict:
        if nodes is None:
            nodes = self.nodes()  # This API call also verifies that the cluster is reachable.
        apps = self.apps()
        pods = self.pods()
        return {
            "connected": True,
            "context": self.resources.context,
            "namespace": self.resources.namespace,
            "nodes": {"total": len(nodes), "ready": sum(node["ready"] == "True" for node in nodes)},
            "apps": len(apps),
            "pods": {
                "total": len(pods),
                "running": sum(pod["phase"] == "Running" for pod in pods),
                "pending": sum(pod["phase"] == "Pending" for pod in pods),
                "failed": sum(pod["phase"] == "Failed" for pod in pods),
            },
        }

    def app(self, name: str) -> dict:
        deployment = self.resources.deployment(name)
        result = _deployment_status(deployment)
        try:
            service = self.resources.service(name)
        except ApiException as error:
            if not _not_found(error):
                raise
            service = None
        if service:
            self._require_child(service, deployment, "Service")
            result["service"] = {
                "name": service.metadata.name,
                "type": service.spec.type,
                "port": service.spec.ports[0].port if service.spec.ports else None,
                "access": (service.metadata.annotations or {}).get(ACCESS_ANNOTATION),
            }
        else:
            result["service"] = None
        result["pods"] = self.pods(name)
        result["events"] = self._pod_events({pod["name"] for pod in result["pods"]})
        return result

    def _pod_events(self, pod_names: set[str]) -> list[dict]:
        if not pod_names:
            return []
        events = self.resources.core.list_namespaced_event(
            self.resources.namespace, field_selector="involvedObject.kind=Pod", _request_timeout=REQUEST_TIMEOUT,
        ).items
        selected = [event for event in events if event.involved_object.name in pod_names]
        selected.sort(key=lambda event: event.last_timestamp or event.event_time
                      or event.metadata.creation_timestamp or datetime.min.replace(tzinfo=timezone.utc),
                      reverse=True)
        return [{"pod": item.involved_object.name, "reason": item.reason, "message": item.message,
                 "type": item.type} for item in selected[:10]]

    def create_app(self, spec: AppSpec) -> dict:
        self.resources.ensure_namespace()
        for read, kind in (
            (self.resources.apps.read_namespaced_deployment, "Deployment"),
            (self.resources.core.read_namespaced_service, "Service"),
            (self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler, "HPA"),
        ):
            try:
                read(spec.name, self.resources.namespace, _request_timeout=REQUEST_TIMEOUT)
            except ApiException as error:
                if _not_found(error):
                    continue
                raise
            raise ClusterError(f"同名 {kind} {spec.name} 已存在，请更换应用名称或先删除原应用。", 409)

        labels = managed_labels(spec.name)
        deployment = self.resources.apps.create_namespaced_deployment(
            self.resources.namespace,
            {
                "apiVersion": "apps/v1", "kind": "Deployment",
                "metadata": {"name": spec.name, "labels": labels},
                "spec": {
                    "replicas": spec.replicas,
                    "selector": {"matchLabels": labels},
                    "template": {"metadata": {"labels": labels}, "spec": {"containers": [{
                        "name": "http", "image": spec.image, "imagePullPolicy": "IfNotPresent",
                        "ports": [{"name": "http", "containerPort": spec.container_port}],
                        "readinessProbe": {"tcpSocket": {"port": "http"}, "periodSeconds": 2},
                        "resources": {"requests": {"cpu": CPU_REQUEST, "memory": MEMORY_REQUEST},
                                      "limits": {"cpu": CPU_LIMIT, "memory": MEMORY_LIMIT}},
                    }]}},
                },
            },
            _request_timeout=REQUEST_TIMEOUT,
        )
        try:
            self.resources.core.create_namespaced_service(
                self.resources.namespace,
                {
                    "apiVersion": "v1", "kind": "Service",
                    "metadata": {"name": spec.name, "labels": labels,
                                 "annotations": {ACCESS_ANNOTATION: LOCAL_ACCESS},
                                 "ownerReferences": [deployment_owner(deployment)]},
                    "spec": {"type": "ClusterIP", "selector": labels,
                             "ports": [{"name": "http", "port": spec.container_port,
                                        "targetPort": spec.container_port}]},
                },
                _request_timeout=REQUEST_TIMEOUT,
            )
        except Exception as error:
            try:
                self.resources.apps.delete_namespaced_deployment(
                    spec.name, self.resources.namespace,
                    body={"preconditions": {"uid": deployment.metadata.uid},
                          "propagationPolicy": "Foreground"},
                    _request_timeout=REQUEST_TIMEOUT,
                )
            except Exception as rollback_error:
                raise ClusterError(
                    f"Service 创建失败，且 Deployment 回滚失败；请检查应用 {spec.name}。"
                    f"原错误：{error}；回滚错误：{rollback_error}。"
                ) from error
            raise
        return {"name": spec.name, "deployment": "created", "service": "created"}

    @staticmethod
    def _require_child(resource, deployment, kind: str) -> None:
        require_managed(resource, kind)
        if (resource.metadata.labels or {}).get(APP_NAME) != deployment.metadata.name:
            raise ClusterError(f"{kind} {resource.metadata.name} 的应用归属不符。", 409)
        require_same_deployment(resource, deployment)
        if not any(owner.kind == "Deployment" and owner.uid == deployment.metadata.uid
                   for owner in resource.metadata.owner_references or []):
            raise ClusterError(f"{kind} {resource.metadata.name} 缺少对应 Deployment 的归属关系。", 409)

    def _child(self, read, name: str, deployment, kind: str):
        try:
            resource = read(name, self.resources.namespace, _request_timeout=REQUEST_TIMEOUT)
        except ApiException as error:
            if _not_found(error):
                return None
            raise
        self._require_child(resource, deployment, kind)
        return resource

    def delete_app(self, name: str) -> dict:
        deployment = self.resources.deployment(name)
        service = self._child(self.resources.core.read_namespaced_service, name, deployment, "Service")
        hpa = self._child(self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler,
                          name, deployment, "HPA")
        if hpa and (hpa.spec.scale_target_ref.kind != "Deployment"
                    or hpa.spec.scale_target_ref.name != name):
            raise ClusterError(f"HPA {name} 的伸缩目标与应用不符。", 409)

        deleted = []
        errors = []
        for kind, resource, delete in (
            ("HPA", hpa, self.resources.autoscaling.delete_namespaced_horizontal_pod_autoscaler),
            ("Service", service, self.resources.core.delete_namespaced_service),
        ):
            if resource is None:
                continue
            try:
                delete(name, self.resources.namespace,
                       body={"preconditions": {"uid": resource.metadata.uid}},
                       _request_timeout=REQUEST_TIMEOUT)
                deleted.append(kind)
            except ApiException as error:
                if _not_found(error):
                    continue
                errors.append(f"{kind}: {error.reason or error}")
        if errors:
            return {"name": name, "deleted": deleted, "success": False, "errors": errors}

        try:
            self.resources.apps.delete_namespaced_deployment(
                name, self.resources.namespace,
                body={"preconditions": {"uid": deployment.metadata.uid},
                      "propagationPolicy": "Foreground"},
                _request_timeout=REQUEST_TIMEOUT,
            )
            deleted.append("Deployment")
        except ApiException as error:
            if not _not_found(error):
                errors.append(f"Deployment: {error.reason or error}")
        return {"name": name, "deleted": deleted, "success": not errors, "errors": errors}

    def delete_apps(self, names: list[str]) -> list[dict]:
        results = []
        for name in dict.fromkeys(names):
            try:
                results.append(self.delete_app(name))
            except ClusterError as error:
                results.append({"name": name, "deleted": [], "success": False, "errors": [str(error)]})
            except API_ERRORS as error:
                results.append({"name": name, "deleted": [], "success": False,
                                "errors": [getattr(error, "reason", None) or str(error)]})
        return results

    def delete_all_apps(self) -> list[dict]:
        return self.delete_apps([item["name"] for item in self.apps()])
