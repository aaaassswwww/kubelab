from datetime import datetime, timezone

from kubernetes.client.exceptions import ApiException

from app.automation.hpa import HpaController
from app.automation.store import PRODUCT_NAME, STORE_PART, store_components
from app.cluster.resources import API_ERRORS, PART_OF, REQUEST_TIMEOUT, ClusterError, api_error


# 验收页读取三种独立信号。
# Deployment 汇报控制器已经观测到的就绪副本数量。
# Service 及 EndpointSlice 反映服务发现和就绪后端。
# HPA 汇报配置、CPU 采样和建议的副本数。
# 各信号可能在不同的控制器周期内更新。
# 捕获时间描述平台读取这一份快照的时刻。
# 短暂的副本与端点差异可用来观察发布和伸缩的收敛过程。
def snapshot(resources) -> dict:
    services = []
    hpa = None
    hpa_error = None
    for component in store_components():
        # 同一 Deployment 快照用于服务行与商品 HPA，避免重复读取。
        # 批次限于已知商城组件，不依赖用户传入任意资源名。
        deployment, error = _read_owned(resources.deployment, component.name, "Deployment")
        # 已部署但尚无 ready 状态记为零。缺失或读失败记为未知。
        ready = None
        if deployment:
            ready = (deployment.status.ready_replicas or 0) if deployment.status else 0
        row = {
            "name": component.name, "title": component.title, "deployment_ready": ready,
            "deployment_error": error or ("Deployment 未部署" if deployment is None else None),
        }
        row.update(_service_status(resources, component.name))
        # Deployment 和 Service 分别记录诊断，Service 可用时仍能定位控制器问题。
        services.append(row)

        # 只有商品参与网页 CPU 压测和 HPA 实验，库存和订单只做服务发现。
        if component.name == PRODUCT_NAME:
            if deployment is None:
                hpa_error = row["deployment_error"]
            else:
                hpa, hpa_error = _read_hpa(resources, deployment, ready)

    # 故障发生在单个读操作时仍返回已有字段，前端据此保留其他行。
    return {
        "context": resources.context, "namespace": resources.namespace,
        "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "services": services, "hpa": hpa, "hpa_error": hpa_error,
    }


# 仓库中的普通应用也可能恰好使用商城约定的名字。
# 资源访问层先检查平台管理标签，这里再检查商城归属。
# 404 对应资源尚未创建，权限不足和连接失败保留诊断文字。
# 每个服务独立读取，使单行问题不会抹掉其余验收数据。
def _read_owned(read, name: str, kind: str):
    try:
        resource = read(name)
        # 禁止把平台管理的同名普通应用算作商城服务。
        if (resource.metadata.labels or {}).get(PART_OF) != STORE_PART:
            raise ClusterError(f"{kind} {name} 不属于商城。", 409)
        return resource, None
    except ClusterError as error:
        return None, str(error)
    except API_ERRORS as error:
        if isinstance(error, ApiException) and error.status == 404:
            return None, None
        return None, str(api_error(f"读取 {kind}", error))


def _service_status(resources, name: str) -> dict:
    service, error = _read_owned(resources.service, name, "Service")
    row = {"dns": None, "port": None, "ready_endpoints": None, "service_error": error}
    if service is None:
        if error is None:
            row["service_error"] = "Service 未部署"
        return row

    # 平台创建的商城 Service 约定单 HTTP TCP 端口。
    # 页面使用 Service 的对内名称和端口，Pod IP 不进入报告。
    # 保留已知 Service 数据，使端点读取失败时仍能定位地址。
    row["dns"] = f"{service.metadata.name}.{resources.namespace}.svc"
    # 使用集群域内的短域名，兼容自定义 cluster domain。
    ports = service.spec.ports or []
    # 不从多端口 Service 中猜测商城流量的实际入口。
    if len(ports) != 1 or ports[0].protocol not in (None, "TCP"):
        row["service_error"] = "Service 端口与商城部署约定不符"
        return row
    row["port"] = ports[0].port

    # EndpointSlice 可按地址类型、端口或后端数量拆分。
    # Kubernetes 使用 Service 名称标签关联同一服务的所有 Slice。
    # 升级期间若存在同名 Service 的旧 Slice，用 UID 排除旧对象。
    # 列表请求失败时不能据此断言没有后端。
    try:
        slices = resources.discovery.list_namespaced_endpoint_slice(
            resources.namespace, label_selector=f"kubernetes.io/service-name={service.metadata.name}",
            _request_timeout=REQUEST_TIMEOUT,
        ).items or []
    except API_ERRORS as error:
        row["service_error"] = str(api_error("读取 EndpointSlice", error))
        return row
    # 空列表是确定的零端点，只有请求失败才保留未知值。
    row["ready_endpoints"] = _ready_endpoints(slices, service.metadata.uid, ports[0].name)
    return row


# 一个后端可在不同 Slice 或 IP 家族中重复出现。
# Pod 引用 UID 优先去重，只有地址的端点按独立地址计数。
# 过滤无端口、与 Service 命名端口不符及明确不就绪的条目。
# Kubernetes API 将缺失的 ready 条件解释为可用。
# 验收表的就绪数量不计正在终止的 Pod。
# 此统计描述流量可选的就绪后端，副本数量仍来自 Deployment。
def _ready_endpoints(slices, service_uid: str, port_name: str | None) -> int:
    endpoints = set()
    for part in slices:
        # 允许自定义控制器的无 owner Slice，只过滤明确关联到旧 Service 的对象。
        if any(owner.kind == "Service" and owner.uid != service_uid for owner in part.metadata.owner_references or []):
            continue
        # Slice 的端口值是后端 targetPort，使用端口名匹配而非比较数值。
        if not any(port.port and (port.name or "") == (port_name or "") and port.protocol in (None, "TCP")
                   for port in part.ports or []):
            continue
        for endpoint in part.endpoints or []:
            conditions = endpoint.conditions
            # terminating 与 ready 分别检查，避免把仍服务旧连接的后端计入。
            if conditions and (conditions.ready is False or conditions.terminating is True):
                continue
            target = endpoint.target_ref
            if target and target.uid:
                endpoints.add(("uid", target.uid))
            else:
                # 没有 Pod 引用的 Slice 仍可提供后端地址。
                endpoints.update(("address", address) for address in endpoint.addresses or [])
    return len(endpoints)


# 复用 HPA 页面相同的指标和伸缩状态解释。
# 商品 Deployment 的 UID 随结果返回，浏览器与压测 Job 的 owner 比较。
# 压测报告只引用实际观测到的 CPU 值，缺失值经 JSON 表示为 null。
# 指标错误只影响 HPA 面板，已有 Service 和端点状态继续可见。
# CPU 比例和毫核数保持同一条 HPA 采样中的原始值。
def _read_hpa(resources, deployment, ready):
    try:
        state = HpaController(resources).status(deployment)
    except ClusterError as error:
        return None, str(error)
    except API_ERRORS as error:
        return None, str(api_error("读取商品 HPA", error))
    # 即便 HPA 未启用，也返回 Deployment UID 和实际就绪数量。
    return {
        "deployment_uid": deployment.metadata.uid, "state": state.state, "enabled": state.enabled,
        "target_cpu": state.config.target_cpu if state.enabled else None,
        "cpu": state.cpu_utilization, "millicores": state.cpu_average_millicores,
        "desired": state.desired_replicas, "ready": ready,
    }, None
