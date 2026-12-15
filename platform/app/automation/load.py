# 网页压力测试在集群内执行，流量通过商品 Service 的 DNS 地址。
# Job 采用短时任务模型并复用商品镜像里的 Python 运行时。
# 平台负责管理 Job 生命周期，压测循环由共享脚本执行。
# 浏览器页面仅在商品就绪后允许提交有效任务。
# 固定名称用于在各浏览器标签页共享同一个任务状态。
# 操作 UID 用来区分先前任务与后续同名运行。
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
# 本地启动脚本设 15 秒采样间隔，便于观测短时压力测试。
# 网页常量与界面展示的并发数和持续时间需要一起维护。
# 脚本从项目根目录定位，部署后台时需要保留 scripts 目录。
# 任务结束集合覆盖正常完成和失败，便于下一轮重新启动。
CONCURRENCY = 16
DURATION_SECONDS = 50
WORKLOAD = Path(__file__).resolve().parents[3] / "scripts" / "product-load.py"
FINISHED = {"completed", "failed"}


# Job 可能还未创建，也可能刚接受删除请求。
# 按结束条件和删除状态映射给前端，避免先出现成功再回到运行中。
# Job 刚建立时 active 计数尚未更新，显示启动中。
# Failed 状态公开控制器的诊断文字，供页面展示。
# Complete 表示任务结束，CPU 降低后还需等待 HPA 的缩容稳定窗口。
# 停止中先检查删除时间戳，因为完成和清理可在不同时刻观察到。
def _status(job: client.V1Job | None) -> dict:
    if job is None:
        return {"phase": "idle"}
    status = job.status
    conditions = {condition.type: condition for condition in status.conditions or []
                  if condition.status == "True"} if status else {}
    detail = None
    # 删除中的 Job 仍由 API 返回，此时前端应关闭开始按钮。
    # 条件从 Kubernetes 归一化后按名称读取，适应不同顺序。
    # 失败说明直接使用控制器消息，帮助定位镜像或任务启动问题。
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


# 控制器只负责固定名称的网页 Job。
# 外部脚本使用独立的随机名称，可以单独观察和清理。
# 任务标签用于识别归属，避免误处理命名空间中的其它 Job。
class ProductLoad:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    # 404 对应无正在处理的任务，其他 API 错误由路由反馈。
    # 同名并不能证明是网页压测，读到对象还要核对两项标签。
    # 需要鉴别外部同名对象时返回冲突，让问题明确可见。
    # 通过 API 读取实时 Job，刷新页面和打开多个标签页都能看到同一状态。
    def _job(self) -> client.V1Job | None:
        try:
            job = self.resources.batch.read_namespaced_job(
                JOB_NAME, self.resources.namespace, _request_timeout=REQUEST_TIMEOUT,
            )
        # 只按名字读取，归属校验完成前先不消费任务的生命周期数据。
        # 客户端响应异常由调用方按集群访问错误保留。
        except ApiException as error:
            if error.status == 404:
                return None
            raise
        if any((job.metadata.labels or {}).get(key) != value for key, value in JOB_LABELS.items()):
            raise ClusterError("已有同名 Job，归属与 KubeLab 网页压力测试不符。", 409)
        return job

    def status(self) -> dict:
        return _status(self._job())

    # 删除带 UID 前置条件，避免旧页面操作到刚替换的任务。
    # Foreground 模式等待依赖 Pod 结束，页面可以显示停止中。
    # Background 模式用于替换已经结束的 Job，交给集群清理历史 Pod。
    # 404 视为任务已离开，连续停止或 TTL 清理均可正常收敛。
    def _delete(self, uid: str, propagation: str) -> None:
        try:
            self.resources.batch.delete_namespaced_job(
                JOB_NAME, self.resources.namespace,
                body=client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=uid),
                                            # 前置 UID 由 Kubernetes 在执行删除时核对。
                                            # 只允许当前读到的任务 UID 停止同一次运行。
                                            propagation_policy=propagation),
                _request_timeout=REQUEST_TIMEOUT,
            )
        except ApiException as error:
            if error.status != 404:
                raise

    # 并发点击开始时复用尚未结束的任务。
    # 新任务必须验证目标 Deployment 与 Service 都是商城组件。
    # 检查关联 UID 以确认 Service 指向当前版本的商品工作负载。
    # 就绪副本为零时拒绝测试，避免把启动中的连接失败当作负载结果。
    # 共享脚本内容随 Job 参数带入，镜像不需要重新为压测打包。
    # 镜像与商品 Deployment 一致，在同一个集群内应已可获取。
    # 脚本读取失败能尽早报错，避免创建无法执行的任务。
    # 任务名固定重用，但每次压测的 HTTP 查询标记是独立的。
    # Job 的 owner reference 绑定商品 Deployment，应用清理时可回收。
    # 运行时使用 Job Pod 的集群 DNS，真实经过 Service 策略。
    # backoffLimit 为零，避免失败重启把两个回合合在同一轮压测。
    # activeDeadlineSeconds 覆盖压测时间和镜像启动、调度的等待时间。
    # 任务容器无需调用 Kubernetes API，因此关闭 ServiceAccount token 挂载。
    # CPU 和内存限制给压测客户端预留独立资源上限。
    # 任务完成后保留短时间供页面读取，之后由 TTL 控制器回收。
    def start(self) -> dict:
        previous = self.status()
        if previous["phase"] not in FINISHED | {"idle"}:
            return previous

        deployment = self.resources.deployment(PRODUCT_NAME)
        service = self.resources.service(PRODUCT_NAME)
        if any((item.metadata.labels or {}).get(PART_OF) != STORE_PART for item in (deployment, service)):
            raise ClusterError("请先部署 KubeLab 的商城示例。", 409)
        # 缺少资源或归属不符时不创建压测，先补齐商品服务。
        # 从应用的就绪副本确认后端可用后，才读取共享负载脚本。
        # 遇到 READY 数为零的情况，用户可以等待新 Pod 进到服务端点。
        require_same_deployment(service, deployment)
        if not deployment.status or not deployment.status.ready_replicas:
            raise ClusterError("等待商品服务的 Pod 就绪后再开始压力测试。", 409)
        try:
            workload = WORKLOAD.read_text(encoding="utf-8")
        except OSError as error:
            raise ClusterError("找不到商品服务的负载脚本。") from error

        if previous["phase"] in FINISHED:
            # 只有任务已终结时才替换旧运行。
            # 采用 Background 删除旧 Job，下一步尝试创建同名新对象。
            # 同名创建冲突时读回并发请求留下的任务状态。
            self._delete(previous["uid"], "Background")
        job = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": JOB_NAME, "labels": JOB_LABELS,
                         "ownerReferences": [deployment_owner(deployment)]},
            # Pod 使用已有商品镜像，在本地集群中减少额外镜像依赖。
            # 商品 Deployment 的 owner reference 让应用清理覆盖配套 Job。
            # 任务模板只运行带独立压测 ID 的脚本，并报告自己的结果。
            "spec": {
                "backoffLimit": 0,
                "activeDeadlineSeconds": DURATION_SECONDS + 90,
                "ttlSecondsAfterFinished": 120,
                "template": {"spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 2,
                    "containers": [{
                        # 重启策略为 Never，让 Job 控制器明确记录成败。
                        # 通过 TTL 保留短期证据，便于演示和查看失败状态。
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
        # 捕获创建冲突时给并行请求返回一致状态。
        # 如果此时任务也已消失，保留 API 错误给上层处理。
        # 停止与开始都由集群中的任务记录串联，保持多标签页一致。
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

    # UID 来自页面读到的任务状态，停止前再比对一次。
    # 已结束、已经在停止或不存在时无需重复发起删除。
    # 提交删除后重新读取状态，页面可以等待清理完成。
    def stop(self, uid: str) -> dict:
        current = self.status()
        if current["phase"] in FINISHED | {"idle", "stopping"}:
            return current
        if current["uid"] != uid:
            raise ClusterError("压力测试任务已更新，请刷新状态后再试。", 409)
        self._delete(uid, "Foreground")
        return self.status()
