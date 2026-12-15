from dataclasses import dataclass

from kubernetes import client
from kubernetes.client.exceptions import ApiException
from kubernetes.utils.quantity import parse_quantity

from app.cluster.resources import (
    API_ERRORS,
    CPU_REQUEST,
    PART_OF,
    REQUEST_TIMEOUT,
    ClusterError,
    ManagedResources,
    deployment_owner,
    managed_labels,
    require_managed,
    require_same_deployment,
)


MAX_INT32 = 2_147_483_647


@dataclass(frozen=True)
class HpaConfig:
    min_replicas: int = 1
    max_replicas: int = 4
    target_cpu: int = 50

    def __post_init__(self):
        for value in (self.min_replicas, self.max_replicas, self.target_cpu):
            if type(value) is not int or not 1 <= value <= MAX_INT32:
                raise ClusterError("副本数和 CPU 目标使用率须为正整数，且不能超过 2147483647。", 422)
        if self.min_replicas > self.max_replicas:
            raise ClusterError("最小副本数不能超过最大副本数。", 422)


@dataclass(frozen=True)
class HpaStatus:
    config: HpaConfig
    enabled: bool
    state: str
    cpu_utilization: int | None = None
    desired_replicas: int | None = None
    conditions: tuple[client.V2HorizontalPodAutoscalerCondition, ...] = ()
    hint: str | None = None
    cpu_average_millicores: float | None = None


def cpu_resource(metrics):
    return next(
        (metric.resource for metric in metrics or []
         if metric.type == "Resource" and metric.resource and metric.resource.name == "cpu"),
        None,
    )


def missing_cpu_requests(containers) -> list[dict]:
    changes = []
    for container in containers:
        resources = container.resources
        requests = (resources.requests or {}) if resources else {}
        if parse_quantity(requests.get("cpu", "0")) > 0:
            continue
        limits = (resources.limits or {}) if resources else {}
        limit = limits.get("cpu", "0")
        request = limit if 0 < parse_quantity(limit) < parse_quantity(CPU_REQUEST) else CPU_REQUEST
        changes.append({"name": container.name, "resources": {"requests": {"cpu": request}}})
    return changes


class HpaController:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    def _current(self, deployment: client.V1Deployment) -> client.V2HorizontalPodAutoscaler | None:
        require_managed(deployment, "Deployment")
        name = deployment.metadata.name
        autoscalers = self.resources.autoscaling.list_namespaced_horizontal_pod_autoscaler(
            self.resources.namespace, _request_timeout=REQUEST_TIMEOUT,
        )
        current = None
        for hpa in autoscalers.items:
            target = hpa.spec.scale_target_ref
            targets_app = target.kind == "Deployment" and target.name == name
            if hpa.metadata.name != name:
                if targets_app:
                    raise ClusterError(f"应用已由 HPA {hpa.metadata.name} 管理，请先处理该 HPA。", 409)
                continue
            require_managed(hpa, "HPA")
            require_same_deployment(hpa, deployment)
            part_of = (deployment.metadata.labels or {}).get(PART_OF)
            if not targets_app or target.api_version != "apps/v1" or (
                part_of and (hpa.metadata.labels or {}).get(PART_OF) != part_of
            ):
                raise ClusterError(f"同名 HPA {name} 的目标或归属与应用不符。", 409)
            current = hpa
        return current

    def _ensure_cpu_requests(self, deployment: client.V1Deployment) -> None:
        pod = deployment.spec.template.spec
        containers = missing_cpu_requests(pod.containers)
        sidecars = missing_cpu_requests(
            container for container in pod.init_containers or []
            if getattr(container, "restart_policy", None) == "Always"
        )
        changes = {}
        if containers:
            changes["containers"] = containers
        if sidecars:
            changes["initContainers"] = sidecars
        if changes:
            self.resources.apps.patch_namespaced_deployment(
                deployment.metadata.name, self.resources.namespace,
                {
                    "metadata": {"resourceVersion": deployment.metadata.resource_version},
                    "spec": {"template": {"spec": changes}},
                },
                _content_type="application/strategic-merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
            )

    def configure(self, deployment: client.V1Deployment, config: HpaConfig, *, keep_existing=False) -> bool:
        """Create or update the CPU autoscaler. Return True only for a new HPA."""
        current = self._current(deployment)
        if current and keep_existing:
            return False

        self._ensure_cpu_requests(deployment)
        name = deployment.metadata.name
        namespace = self.resources.namespace
        autoscaling = self.resources.autoscaling
        spec = {
            "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": name},
            "minReplicas": config.min_replicas,
            "maxReplicas": config.max_replicas,
            "metrics": [{
                "type": "Resource",
                "resource": {
                    "name": "cpu", "target": {"type": "Utilization", "averageUtilization": config.target_cpu},
                },
            }],
        }
        if current:
            autoscaling.patch_namespaced_horizontal_pod_autoscaler(
                name, namespace,
                {"metadata": {"resourceVersion": current.metadata.resource_version}, "spec": spec},
                _content_type="application/merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
            )
            return False

        labels = managed_labels(name)
        if part_of := (deployment.metadata.labels or {}).get(PART_OF):
            labels[PART_OF] = part_of
        body = {
            "apiVersion": "autoscaling/v2",
            "kind": "HorizontalPodAutoscaler",
            "metadata": {"name": name, "labels": labels, "ownerReferences": [deployment_owner(deployment)]},
            "spec": spec,
        }
        try:
            autoscaling.create_namespaced_horizontal_pod_autoscaler(namespace, body, _request_timeout=REQUEST_TIMEOUT)
        except ApiException as error:
            if error.status == 409 and keep_existing and self._current(deployment):
                return False
            raise
        return True

    def status(self, deployment: client.V1Deployment) -> HpaStatus:
        hpa = self._current(deployment)
        if not hpa:
            return HpaStatus(HpaConfig(), False, "未启用")

        resource = cpu_resource(hpa.spec.metrics)
        target = resource.target.average_utilization if resource else None
        config = HpaConfig(hpa.spec.min_replicas or 1, hpa.spec.max_replicas, target or HpaConfig().target_cpu)
        status = hpa.status
        if not target:
            return HpaStatus(config, False, "尚未配置 CPU 使用率目标")
        if not status or (
            status.observed_generation is not None and hpa.metadata.generation is not None
            and status.observed_generation < hpa.metadata.generation
        ):
            return HpaStatus(config, True, "等待控制器同步")

        conditions = tuple(status.conditions or [])
        by_type = {condition.type: condition for condition in conditions}
        able = by_type.get("AbleToScale")
        active = by_type.get("ScalingActive")
        limited = by_type.get("ScalingLimited")
        hint = None
        if able and able.status == "False":
            state, hint = "暂未生效", "HPA 暂时无法调整副本数。"
        elif active and active.status == "False":
            state, hint = "暂未生效", "HPA 暂时无法根据 CPU 指标计算副本数。"
        elif not active or active.status != "True":
            state = "等待 CPU 指标"
        elif able and able.status == "True" and able.reason == "ScaleDownStabilized":
            state, hint = "等待缩容", "HPA 正在等待缩容稳定窗口结束，暂时保留近期建议的副本数。"
        elif limited and limited.status == "True":
            state = {
                "TooManyReplicas": "扩容受副本上限限制",
                "TooFewReplicas": "缩容受副本下限限制",
            }.get(limited.reason, "伸缩受到限制")
        else:
            state = "运行中"
        cpu = cpu_resource(status.current_metrics) if active and active.status == "True" else None
        reading = cpu.current if cpu else None
        average = reading.average_value if reading else None
        return HpaStatus(
            config, True, state,
            cpu_utilization=reading.average_utilization if reading else None,
            desired_replicas=status.desired_replicas,
            conditions=conditions,
            hint=hint,
            cpu_average_millicores=float(parse_quantity(average) * 1000) if average is not None else None,
        )

    def metrics_warning(self) -> str | None:
        try:
            self.resources.metrics.list_namespaced_custom_object(
                "metrics.k8s.io", "v1beta1", self.resources.namespace, "pods", _request_timeout=REQUEST_TIMEOUT,
            )
        except API_ERRORS as error:
            if isinstance(error, ApiException) and error.status in (401, 403):
                return "当前 kubeconfig 无权读取 CPU 指标，请通过 HPA 状态确认伸缩是否生效。"
            return "CPU 指标服务不可用。请检查 Minikube 的 metrics-server 插件和 kubectl top pods。"
        return None
