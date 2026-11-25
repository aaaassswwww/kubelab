from contextlib import contextmanager
import json
import os

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException
from urllib3.exceptions import HTTPError


NAMESPACE = "kubelab"
MANAGED_BY = "app.kubernetes.io/managed-by"
MANAGER = "kubelab"
APP_NAME = "app.kubernetes.io/name"
PART_OF = "app.kubernetes.io/part-of"
ACCESS_ANNOTATION = "kubelab.io/access"
LOCAL_ACCESS = "local"
INTERNAL_ACCESS = "internal"
CPU_REQUEST = "100m"
REQUEST_TIMEOUT = (3, 5)
API_ERRORS = (ApiException, HTTPError)


class ClusterError(Exception):
    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


def api_error(action: str, error: Exception) -> ClusterError:
    if isinstance(error, ApiException):
        try:
            body = json.loads(error.body or "{}")
        except (ValueError, TypeError):
            body = {}
        message = body.get("message") if isinstance(body, dict) else None
        detail = message or error.reason or "Kubernetes API 请求失败"
        status = error.status if error.status in (401, 403, 404, 409, 422) else 503
        return ClusterError(f"{action}失败（HTTP {error.status}）：{detail}", status)
    return ClusterError(f"{action}失败，无法连接 Kubernetes API。请检查本地集群。")


def managed_labels(name: str) -> dict[str, str]:
    return {MANAGED_BY: MANAGER, APP_NAME: name}


def require_managed(resource, kind: str) -> None:
    metadata = resource.metadata
    if (metadata.labels or {}).get(MANAGED_BY) != MANAGER:
        raise ClusterError(f"{kind} {metadata.name} 不归 KubeLab 管理。", 409)
    if metadata.deletion_timestamp:
        raise ClusterError(f"{kind} {metadata.name} 正在删除，请稍后重试。", 409)


def deployment_owner(deployment: client.V1Deployment) -> dict[str, str]:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "name": deployment.metadata.name,
        "uid": deployment.metadata.uid,
    }


def require_same_deployment(resource, deployment: client.V1Deployment) -> None:
    for owner in resource.metadata.owner_references or []:
        if owner.kind == "Deployment" and owner.uid != deployment.metadata.uid:
            raise ClusterError(f"资源 {resource.metadata.name} 属于另一份 Deployment。", 409)


class ManagedResources:
    namespace = NAMESPACE

    def __init__(self, api_client: client.ApiClient, context: str):
        self.context = context
        self.apps = client.AppsV1Api(api_client)
        self.core = client.CoreV1Api(api_client)
        self.autoscaling = client.AutoscalingV2Api(api_client)
        self.metrics = client.CustomObjectsApi(api_client)

    def list_deployments(self) -> list[client.V1Deployment]:
        try:
            result = self.apps.list_namespaced_deployment(
                self.namespace, label_selector=f"{MANAGED_BY}={MANAGER}",
                _request_timeout=REQUEST_TIMEOUT,
            )
        except ApiException as error:
            if error.status == 404:
                return []
            raise
        return sorted(result.items, key=lambda item: item.metadata.name)

    def deployment(self, name: str) -> client.V1Deployment:
        deployment = self.apps.read_namespaced_deployment(
            name, self.namespace, _request_timeout=REQUEST_TIMEOUT,
        )
        require_managed(deployment, "Deployment")
        return deployment

    def service(self, name: str) -> client.V1Service:
        service = self.core.read_namespaced_service(name, self.namespace, _request_timeout=REQUEST_TIMEOUT)
        require_managed(service, "Service")
        return service

    def list_services(self) -> list[client.V1Service]:
        result = self.core.list_namespaced_service(
            self.namespace, label_selector=f"{MANAGED_BY}={MANAGER}", _request_timeout=REQUEST_TIMEOUT,
        )
        return result.items

    def ensure_namespace(self) -> None:
        try:
            namespace = self.core.read_namespace(self.namespace, _request_timeout=REQUEST_TIMEOUT)
        except ApiException as error:
            if error.status != 404:
                raise
            try:
                namespace = self.core.create_namespace(
                    {"metadata": {"name": self.namespace}}, _request_timeout=REQUEST_TIMEOUT,
                )
            except ApiException as conflict:
                if conflict.status != 409:
                    raise
                namespace = self.core.read_namespace(self.namespace, _request_timeout=REQUEST_TIMEOUT)
        if namespace.metadata.deletion_timestamp:
            raise ClusterError(f"命名空间 {self.namespace} 正在删除，请稍后重试。", 409)

    def ensure_deployment(self, body: dict) -> tuple[client.V1Deployment, bool]:
        return self._get_or_create(
            self.apps.read_namespaced_deployment, self.apps.create_namespaced_deployment, body,
        )

    def ensure_service(self, body: dict) -> tuple[client.V1Service, bool]:
        return self._get_or_create(self.core.read_namespaced_service, self.core.create_namespaced_service, body)

    def _get_or_create(self, read, create, body):
        metadata = body["metadata"]
        name = metadata["name"]
        created = False
        try:
            resource = read(name, self.namespace, _request_timeout=REQUEST_TIMEOUT)
        except ApiException as error:
            if error.status != 404:
                raise
            try:
                resource = create(self.namespace, body, _request_timeout=REQUEST_TIMEOUT)
                created = True
            except ApiException as conflict:
                if conflict.status != 409:
                    raise
                resource = read(name, self.namespace, _request_timeout=REQUEST_TIMEOUT)

        require_managed(resource, body["kind"])
        labels = resource.metadata.labels or {}
        if any(labels.get(key) != value for key, value in metadata["labels"].items()):
            raise ClusterError(f"同名 {body['kind']} {name} 的应用归属标识不符。", 409)
        return resource, created


@contextmanager
def connect():
    context = os.environ.get("KUBELAB_KUBE_CONTEXT", "minikube")
    try:
        api_client = config.new_client_from_config(
            config_file=os.environ.get("KUBECONFIG"), context=context, persist_config=False,
        )
    except (ConfigException, OSError, ValueError) as error:
        raise ClusterError(f"无法加载 Kubernetes 上下文 {context}，请检查 Minikube 和 kubeconfig。") from error

    with api_client:
        yield ManagedResources(api_client, context)
