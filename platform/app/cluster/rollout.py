# 滚动更新把详情页的镜像修改、滚动重启和版本回滚转换为 Deployment 补丁。
# 修订历史直接读取归属于当前 Deployment UID 的 ReplicaSet，不依赖平台数据库。
# 更新只修改主容器镜像或 Pod 模板注解，保留资源规格、探针、环境变量与 HPA。
# 所有补丁携带 resourceVersion，防止覆盖并行发生的配置修改。
# 回滚复制目标版本的 Pod 模板，让 Deployment 控制器重新执行滚动发布。
# 一次发布修改工作负载的期望模板，Pod 替换由 Kubernetes 完成。
# 同一 Deployment 的各修订可能同时存在，旧副本在滚动期间仍可运行。
# 期望模板与观测状态可能短暂不同步，各字段需要按资源世代解释。
# 接口通过自带的前置版本约束与集群中的其他写入者协作。
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import re

from kubernetes import client

from app.cluster.resources import (
    REQUEST_TIMEOUT,
    ClusterError,
    ManagedResources,
    require_managed,
)


# 这两个注解是 Kubernetes 发布流程的通用约定。
# revision 由 Deployment 控制器维护在 Deployment 和 ReplicaSet 上。
# change-cause 由平台写入 Pod 模板，用于在修订历史中说明变更来源。
REVISION_ANNOTATION = "deployment.kubernetes.io/revision"
CHANGE_CAUSE = "kubernetes.io/change-cause"
RESTARTED_AT = "kubelab.io/restartedAt"
# 整数参数沿用 API 的 32 位上限。
# 百分比策略保留百分号，让 Kubernetes 以当前期望副本数计算实际数量。
# 平台展示的默认值对应原生 RollingUpdate。
MAX_POLICY_VALUE = 2_147_483_647
DEFAULT_POLICY_SURGE = "25%"
DEFAULT_POLICY_UNAVAILABLE = "25%"
DEFAULT_MIN_READY_SECONDS = 0
DEFAULT_PROGRESS_DEADLINE_SECONDS = 600
ROLLOUT_VALUE_PATTERN = re.compile(r"([0-9]+)(%)?\Z")


@dataclass(frozen=True)
# 一个修订版本对应一个归属于当前 Deployment 的 ReplicaSet。
# 副本数显示该 ReplicaSet 当前保留的期望与就绪数量。
# current 标记 Deployment 当前指向的版本，用于禁用重复回滚。
# 修订号来自控制器注解，时间采用 ReplicaSet 的创建时间。
# 一个 ReplicaSet 可以在历史记录中存在但没有运行副本。
# 页面按修订号排序，与底层列表返回顺序无关。
class Revision:
    number: int
    image: str | None
    desired_replicas: int
    ready_replicas: int
    change_cause: str | None
    created_at: str | None
    current: bool


@dataclass(frozen=True)
# 状态字段直接取自 Deployment 的 spec 与 status，与 kubectl rollout status 口径一致。
# current_revision 来自 Deployment 注解，供页面对照修订历史。
# hint 在失败、等待或暂停时给出可读说明。
# 期望副本来自 spec，四种实际计数来自同一份 status。
# updated 指向新模板，available 还考虑最短就绪时间。
# 读取不到控制器状态时，保留期望副本用于表示等待。
class RolloutStatus:
    state: str
    desired_replicas: int
    updated_replicas: int
    ready_replicas: int
    available_replicas: int
    current_replicas: int
    current_revision: int | None
    revisions: tuple[Revision, ...] = ()
    hint: str | None = None


# 发布策略的副本约束可写成非负整数或 0–100% 百分比。
# 表单和 Kubernetes API 都可能给出整数或字符串，统一归一化后再比较和提交。
# 纯数字字符串按整数处理，百分比字符串去掉前导零，避免等价配置被误判为变化。
# 布尔值不能当作整数，整数与百分比都限制在 Kubernetes 字段可接受的范围。
def _normalize_rollout_value(value, label: str) -> int | str:
    # 统一错误信息让范围错误和词法错误对同一个表单字段采用相同提示。
    # 数字明确消化空白及前导零，再比较策略条件。
    message = f"{label} 须为非负整数，或 0–100% 的百分比。"
    if type(value) is int:
        if not 0 <= value <= MAX_POLICY_VALUE:
            raise ClusterError(message, 422)
        return value
    if isinstance(value, str):
        match = ROLLOUT_VALUE_PATTERN.fullmatch(value.strip())
        if match:
            number = int(match[1])
            if match[2]:
                if number <= 100:
                    return f"{number}%"
            elif number <= MAX_POLICY_VALUE:
                return number
    raise ClusterError(message, 422)


# 零副本和零百分比约束都无法为滚动发布提供替换空间。
# 只有至少留出一个方向的空间，控制器才能推进替换。
def _is_zero_constraint(value: int | str) -> bool:
    return value == 0 or value == "0%"


@dataclass(frozen=True)
# 策略参数读取时缺失字段使用 Kubernetes 默认值。
# strategy_type 只用于展示当前策略；配置接口仅接受 RollingUpdate。
# 参数在构造时归一化并校验，HTML 表单和直接调用共享同一规则。
# maxSurge 与 maxUnavailable 不能同时为 0，进度超时必须大于最小就绪时间。
class RolloutPolicy:
    max_surge: int | str = DEFAULT_POLICY_SURGE
    max_unavailable: int | str = DEFAULT_POLICY_UNAVAILABLE
    min_ready_seconds: int = DEFAULT_MIN_READY_SECONDS
    progress_deadline_seconds: int = DEFAULT_PROGRESS_DEADLINE_SECONDS
    strategy_type: str = "RollingUpdate"

    def __post_init__(self):
        # 冻结的策略对象保存规范化值，序列化不会再次解析字符串。
        # 控制器返回的策略与用户提交的策略共用规范化规则。
        surge = _normalize_rollout_value(self.max_surge, "maxSurge")
        unavailable = _normalize_rollout_value(self.max_unavailable, "maxUnavailable")
        object.__setattr__(self, "max_surge", surge)
        object.__setattr__(self, "max_unavailable", unavailable)
        # 就绪时间允许为零，进度截止时间至少需要一个正值。
        # 截止期限需要允许新副本经历规定的最短就绪时间。
        for label, value, minimum in (
            ("minReadySeconds", self.min_ready_seconds, 0),
            ("progressDeadlineSeconds", self.progress_deadline_seconds, 1),
        ):
            if type(value) is not int or not minimum <= value <= MAX_POLICY_VALUE:
                raise ClusterError(f"{label} 须为不小于 {minimum} 的整数，且不能超过 2147483647。", 422)
        if self.progress_deadline_seconds <= self.min_ready_seconds:
            raise ClusterError("progressDeadlineSeconds 必须大于 minReadySeconds。", 422)
        if _is_zero_constraint(surge) and _is_zero_constraint(unavailable):
            raise ClusterError("maxSurge 和 maxUnavailable 不能同时为 0。", 422)
        if not isinstance(self.strategy_type, str) or not self.strategy_type:
            raise ClusterError("发布策略类型须为非空字符串。", 422)


# 镜像格式校验与普通应用部署保持一致。
# 空白字符会破坏镜像引用解析，前后空格也不自动修剪，避免提交意外标签。
# 这里验证通用镜像引用输入格式。
# 仓库认证、镜像是否存在及架构匹配随后由容器运行时处理。
def validate_image(image: str) -> str:
    if not image or image.strip() != image or any(char.isspace() for char in image):
        raise ClusterError("请填写不含空格的镜像地址。", 422)
    return image


# 平台创建的应用与商城组件都把工作容器放在容器列表首项。
# 返回名称和当前镜像，供只按容器名提交镜像补丁使用。
# 读取可能来自刚部署的应用或外部修改过的对象。
# 容器字段缺失时报告资源冲突，避免对不完整对象发补丁。
def _primary_container(deployment):
    containers = deployment.spec.template.spec.containers if (
        deployment.spec and deployment.spec.template and deployment.spec.template.spec
    ) else []
    if not containers:
        raise ClusterError("Deployment 缺少可更新的容器。", 409)
    container = containers[0]
    return container.name, container.image


# 注解可能缺失或由外部工具写成非数字文本，此时不进入修订历史。
# 同一个解析器用于 Deployment 当前版本和 ReplicaSet 历史版本。
# 正整数约束也使排序和回滚表单使用相同标识。
def _revision_number(metadata) -> int | None:
    value = (metadata.annotations or {}).get(REVISION_ANNOTATION)
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


# ReplicaSet 的 Pod 模板中可能有多个容器，按当前主容器名称查找镜像。
# 找不到同名容器时退回模板首项，兼容外部改动过容器顺序的历史版本。
# 读取指定历史版本时对照当前工作容器名。
# 旧模板与当前模板容器列表不同也可以展示最相关的镜像。
def _template_image(template, container_name: str | None) -> str | None:
    containers = template.spec.containers if template and template.spec else []
    if not containers:
        return None
    for container in containers:
        if container.name == container_name:
            return container.image
    return containers[0].image


# 时间为易读文本放到状态对象中，模板无需处理时区或格式异常。
# API 时间值进入界面前转成部署平台的本地时间。
# 早期对象缺失创建时间时由页面保留空缺。
def _timestamp(value) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone()
    return value.strftime("%Y-%m-%d %H:%M:%S")


# Deployment 优先标注当前修订版本；缺失时由调用方使用历史中的最大版本号。
def _deployment_revision(deployment) -> int | None:
    return _revision_number(deployment.metadata)


# 序列化 ReplicaSet 的 Pod 模板，生成可直接提交给 Kubernetes API 的字典。
# 测试和外部调用可能传入普通字典，保持原样并复制，避免修改调用方对象。
# 回滚会向字典写入新的变更原因。
# 先从 Kubernetes 模型生成独立字典，可保留目标 ReplicaSet 原本的展示信息。
def _serialize_template(template) -> dict:
    if isinstance(template, dict):
        return deepcopy(template)
    return client.ApiClient().sanitize_for_serialization(template)


class RolloutController:
    def __init__(self, resources: ManagedResources):
        self.resources = resources

    # 只枚举归属于当前 Deployment UID 的 ReplicaSet。
    # 同名重建前后或其它 Deployment 的 ReplicaSet 即使带相同 revision 注解也被排除。
    # 返回可解析出修订号的列表，按版本号从新到旧排序。
    # 列表中可能包含同名应用重建之前留下的旧 ReplicaSet。
    # 校验 ownerReference 的类型与 UID 是接受历史版本的两个必要条件。
    # ReplicaSet 常由控制器创建，平台标签只作为辅助信息。
    def _owned_replica_sets(self, deployment) -> list[tuple[int, object]]:
        replica_sets = self.resources.apps.list_namespaced_replica_set(
            self.resources.namespace, _request_timeout=REQUEST_TIMEOUT,
        ).items or []
        owned = []
        for replica_set in replica_sets:
            owners = replica_set.metadata.owner_references or []
            if not any(owner.kind == "Deployment" and owner.uid == deployment.metadata.uid for owner in owners):
                continue
            # 无有效修订记录的对象可以继续在 Kubernetes 中运行。
            # 交互入口只展示可用稳定编号引用的版本。
            number = _revision_number(replica_set.metadata)
            if number is not None:
                owned.append((number, replica_set))
        # 最新历史置顶便于在操作区快速选中目标。
        # 原生 Deployment revision 注解存在时仍优先采用该值。
        owned.sort(key=lambda item: item[0], reverse=True)
        return owned

    # 汇总 Deployment 状态并生成修订历史。
    # 确认控制器观察到当前配置后，条件才能描述当前这次发布。
    # 完成判定与 kubectl rollout status 一致：已更新、当前、可用副本都达到期望。
    def status(self, deployment) -> RolloutStatus:
        require_managed(deployment, "Deployment")
        owned = self._owned_replica_sets(deployment)
        # 控制器可能在首次同步前尚未写入版本注解。
        # 有历史时暂用最近修订改善页面可读性。
        current_revision = _deployment_revision(deployment)
        if current_revision is None and owned:
            current_revision = owned[0][0]
        container_name = None
        containers = deployment.spec.template.spec.containers if (
            deployment.spec and deployment.spec.template and deployment.spec.template.spec
        ) else []
        if containers:
            container_name = containers[0].name

        # 历史列表与当前状态在同一次读取中整理。
        # 即使当前发布需要等待，仍可以查看之前保留的 ReplicaSet。
        revisions = []
        for number, replica_set in owned:
            # 修订行展示对应历史模板的镜像，与当前应用镜像并列用于核对。
            # 读取到的数据为空时保留修订号和已有副本信息。
            template = replica_set.spec.template if replica_set.spec else None
            annotations = (template.metadata.annotations or {}) if (
                template and template.metadata
            ) else {}
            spec = replica_set.spec
            revisions.append(Revision(
                number=number,
                image=_template_image(template, container_name),
                desired_replicas=(spec.replicas or 0) if spec else 0,
                ready_replicas=(replica_set.status.ready_replicas or 0) if replica_set.status else 0,
                change_cause=annotations.get(CHANGE_CAUSE),
                created_at=_timestamp(replica_set.metadata.creation_timestamp),
                current=number == current_revision,
            ))

        # 副本目标变化可以来源于 HPA 或手动设置。
        # 由 Deployment 共同协调副本缩放与滚动策略。
        desired = deployment.spec.replicas if deployment.spec.replicas is not None else 0
        state = deployment.status
        updated = (state.updated_replicas or 0) if state else 0
        ready = (state.ready_replicas or 0) if state else 0
        available = (state.available_replicas or 0) if state else 0
        current = (state.replicas or 0) if state else 0

        # 条件对象由控制器填充，依据类型读取可适应 API 返回顺序。
        # 先检查同步世代，上一代的失败诊断可能残留在当前快照。
        # 失败通常由发布进度超时或创建副本失败触发。
        # 等待控制器处理新 generation 时，这些失败条件属于上一轮。
        conditions = {condition.type: condition for condition in state.conditions or []} if state else {}
        progressing = conditions.get("Progressing")
        replica_failure = conditions.get("ReplicaFailure")
        hint = None
        # 暂停取当前 spec，是用户当前配置中可即刻读取的状态。
        # 控制器处理其他变更以后才会刷新相关的发布条件。
        if getattr(deployment.spec, "paused", False):
            phase = "已暂停"
            hint = "Deployment 当前处于暂停状态，新的滚动更新不会继续推进。"
        elif not state or state.observed_generation is None or (
            deployment.metadata.generation is not None
            and state.observed_generation < deployment.metadata.generation
        ):
            phase = "等待控制器同步"
            hint = "等待 Deployment 控制器观察到最新配置。"
        elif progressing and progressing.status == "False":
            phase = "更新失败"
            hint = progressing.message or progressing.reason or "Deployment 报告更新进度异常。"
        # 新副本可能因调度或资源配额等因素未能创建。
        # 原生 condition 的原因或消息供用户检查详细问题。
        elif replica_failure and replica_failure.status == "True":
            phase = "更新失败"
            hint = replica_failure.message or replica_failure.reason or "Deployment 无法创建新版本 Pod。"
        # 稳定要求目标规模、新模板和可用副本同时对齐。
        # 新副本刚就绪时仍可能处在最短就绪窗口内。
        elif updated == desired and current == updated and available == updated:
            phase = "已稳定"
        # 新旧副本并行存在时，当前副本数可能高于期望。
        # 根据已更新数量可以区分正在推新和正在等待旧副本退出。
        elif updated < desired or current > updated:
            phase = "滚动更新中"
            hint = ("正在创建或替换 Pod，逐步达到期望副本数。" if updated < desired
                    else "新版本 Pod 已创建，正在等待旧版本 Pod 退出。")
        else:
            phase = "等待 Pod 就绪"
            hint = "正在等待新版本 Pod 就绪并变为可用。"

        # 调用者收到一个汇总快照，而非跨不同时间分别请求每项数据。
        # 页面将它和发布历史一同展示，避免把记录时间当作完成时间。
        return RolloutStatus(
            state=phase,
            desired_replicas=desired,
            updated_replicas=updated,
            ready_replicas=ready,
            available_replicas=available,
            current_replicas=current,
            current_revision=current_revision,
            revisions=tuple(revisions),
            hint=hint,
        )

    # 读取当前发布策略，缺失字段回落到 Kubernetes 默认值。
    # 非 RollingUpdate 策略也返回类型供页面提示，但配置入口只开放 RollingUpdate。
    # 读取显式策略字段时保留数值与百分比两种文本形式。
    # 旧应用可能依赖 Kubernetes 默认值，表单仍需显示可编辑值。
    def policy(self, deployment) -> RolloutPolicy:
        require_managed(deployment, "Deployment")
        spec = deployment.spec
        strategy = getattr(spec, "strategy", None) if spec else None
        strategy_type = (getattr(strategy, "type", None) if strategy else None) or "RollingUpdate"
        rolling = getattr(strategy, "rolling_update", None) if strategy else None
        max_surge = getattr(rolling, "max_surge", None) if rolling else None
        max_unavailable = getattr(rolling, "max_unavailable", None) if rolling else None
        min_ready_seconds = getattr(spec, "min_ready_seconds", None) if spec else None
        progress_deadline_seconds = getattr(spec, "progress_deadline_seconds", None) if spec else None
        return RolloutPolicy(
            max_surge=DEFAULT_POLICY_SURGE if max_surge is None else max_surge,
            max_unavailable=DEFAULT_POLICY_UNAVAILABLE if max_unavailable is None else max_unavailable,
            min_ready_seconds=DEFAULT_MIN_READY_SECONDS if min_ready_seconds is None else min_ready_seconds,
            progress_deadline_seconds=(
                DEFAULT_PROGRESS_DEADLINE_SECONDS if progress_deadline_seconds is None
                else progress_deadline_seconds
            ),
            strategy_type=strategy_type,
        )

    # 只补丁策略类型、滚动参数和两个时间字段，保留 Pod 模板、副本与资源规格。
    # 现有策略不是 RollingUpdate 时拒绝修改，避免把 Recreate 隐式切回滚动更新。
    # 归一化后与当前配置一致返回 422，不提交无意义补丁。
    # 策略写入前验证当前对象仍使用 RollingUpdate。
    # 相同配置可以在读取阶段判断，省掉一次 API patch。
    # 策略配置与 Pod 模板互相独立，下一次发布会读取新的约束。
    def configure_policy(self, deployment, policy: RolloutPolicy) -> None:
        require_managed(deployment, "Deployment")
        if not isinstance(policy, RolloutPolicy):
            raise ClusterError("发布策略参数无效。", 422)
        if policy.strategy_type != "RollingUpdate":
            raise ClusterError("仅支持配置 RollingUpdate 策略。", 409)
        current = self.policy(deployment)
        if current.strategy_type != "RollingUpdate":
            raise ClusterError(
                f"当前部署策略为 {current.strategy_type}，仅支持配置 RollingUpdate 策略。", 409,
            )
        if (
            policy.max_surge == current.max_surge
            and policy.max_unavailable == current.max_unavailable
            and policy.min_ready_seconds == current.min_ready_seconds
            and policy.progress_deadline_seconds == current.progress_deadline_seconds
        ):
            raise ClusterError("发布策略与当前配置相同。", 422)
        patch = {
            "metadata": {"resourceVersion": deployment.metadata.resource_version},
            "spec": {
                "strategy": {
                    "type": "RollingUpdate",
                    "rollingUpdate": {
                        "maxSurge": policy.max_surge,
                        "maxUnavailable": policy.max_unavailable,
                    },
                },
                "minReadySeconds": policy.min_ready_seconds,
                "progressDeadlineSeconds": policy.progress_deadline_seconds,
            },
        }
        self.resources.apps.patch_namespaced_deployment(
            deployment.metadata.name, self.resources.namespace, patch,
            _content_type="application/strategic-merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
        )

    # 只补丁主容器镜像和变更说明。
    # 资源请求与限制、环境变量、端口和探针由战略合并补丁按容器名保留。
    # 提交新镜像前拒绝非法值与原值相同的情况，避免无意义的滚动更新。
    # 战略合并使用容器名称作为列表元素的选择键。
    # 补丁避免整体重写资源列表，让 HPA request 和服务探针得以保留。
    # 版本检查冲突时应重新加载应用详情再提交。
    def update_image(self, deployment, image: str) -> None:
        require_managed(deployment, "Deployment")
        validate_image(image)
        container_name, current_image = _primary_container(deployment)
        if image == current_image:
            raise ClusterError("新镜像与当前镜像相同。", 422)
        patch = {
            "metadata": {"resourceVersion": deployment.metadata.resource_version},
            "spec": {"template": {
                "metadata": {"annotations": {CHANGE_CAUSE: f"更新镜像为 {image}"}},
                "spec": {"containers": [{"name": container_name, "image": image}]},
            }},
        }
        self.resources.apps.patch_namespaced_deployment(
            deployment.metadata.name, self.resources.namespace, patch,
            _content_type="application/strategic-merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
        )

    # 只更新 Pod 模板注解即可让 Deployment 生成新的 ReplicaSet 并滚动替换 Pod。
    # 时间戳精确到微秒，避免同一秒内连续重启被 Kubernetes 视为无变化。
    # 返回时间戳便于页面或调用方记录本次触发时刻。
    # 模板注解改变后，控制器计算出的模板哈希将改变。
    # 新 ReplicaSet 仍使用相同主容器镜像，按现有策略更新副本。
    def restart(self, deployment) -> str:
        require_managed(deployment, "Deployment")
        stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        patch = {
            "metadata": {"resourceVersion": deployment.metadata.resource_version},
            "spec": {"template": {"metadata": {"annotations": {
                RESTARTED_AT: stamp,
                CHANGE_CAUSE: "滚动重启",
            }}}},
        }
        self.resources.apps.patch_namespaced_deployment(
            deployment.metadata.name, self.resources.namespace, patch,
            _content_type="application/strategic-merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
        )
        return stamp

    # 回滚目标必须属于当前 Deployment 且不是当前版本。
    # 复制目标 ReplicaSet 的 Pod 模板，并在其注解中记录回滚来源。
    # 其它 Deployment 字段（副本数、策略等）不在补丁内，HPA 与 Service 保持不变。
    # 修订记录可能在读完列表之后被控制器清理。
    # 读取当前 Deployment 与写入模板仍由 resourceVersion 协调版本。
    # 历史模板包含当时的容器、环境和探针设置。
    def rollback(self, deployment, revision: int) -> None:
        require_managed(deployment, "Deployment")
        if type(revision) is not int or revision < 1:
            raise ClusterError("修订版本须为正整数。", 422)
        owned = self._owned_replica_sets(deployment)
        target = next((replica_set for number, replica_set in owned if number == revision), None)
        if target is None:
            raise ClusterError(f"未找到修订版本 {revision}，可能已被修订历史清理。", 404)
        current_revision = _deployment_revision(deployment)
        if current_revision is None and owned:
            current_revision = owned[0][0]
        if revision == current_revision:
            raise ClusterError(f"修订版本 {revision} 已是当前版本，无需回滚。", 409)
        # 选中的版本需要具备可写回的完整容器模板。
        # 对应副本当前规模可为零，回滚仍可以触发一次新发布。
        template = target.spec.template if target.spec else None
        containers = template.spec.containers if template and template.spec else []
        if not containers:
            raise ClusterError("该修订版本缺少可恢复的 Pod 模板。", 409)
        body = _serialize_template(template)
        metadata = body.get("metadata") or {}
        annotations = dict(metadata.get("annotations") or {})
        # 本次操作说明写在新模板注解上，后续修订历史可追溯到来源版本。
        # 使用历史模板的同时让新修订保留明确的操作来源。
        annotations[CHANGE_CAUSE] = f"回滚到修订版本 {revision}"
        metadata["annotations"] = annotations
        body["metadata"] = metadata
        patch = {
            "metadata": {"resourceVersion": deployment.metadata.resource_version},
            "spec": {"template": body},
        }
        self.resources.apps.patch_namespaced_deployment(
            deployment.metadata.name, self.resources.namespace, patch,
            _content_type="application/strategic-merge-patch+json", _request_timeout=REQUEST_TIMEOUT,
        )
