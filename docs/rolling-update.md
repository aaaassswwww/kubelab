# 应用滚动更新与版本回滚功能说明与设计计划

## 1. 背景与现状

当前平台已经支持部署应用、查看状态、配置 CPU HPA、一键部署商城、压力测试和流量分布查看。但需求书首版将「应用版本升级」列在范围之外，现有实现中更新应用镜像只能：

1. 在应用管理中删除原应用（Deployment、Service、HPA 一并清理）；
2. 重新填写表单部署同名应用；
3. 重新配置 HPA、等待 Pod 重新就绪。

这种方式会造成服务中断、丢失 HPA 参数，也无法在更新失败后回到上一个可用版本，不适合演示 Kubernetes 最核心的滚动发布能力。本次扩展在现有平台内补齐这一能力，同时保持平台一贯的资源归属保护与错误处理方式。

## 2. 扩展目标与范围

### 2.1 本次实现

1. **镜像滚动更新**：在应用详情页修改应用镜像。平台只更新 Deployment Pod 模板中的主容器镜像，由 Kubernetes 按默认 RollingUpdate 策略逐步创建新 Pod、替换旧 Pod，不删除重建 Deployment、Service、HPA，也不改变副本数、资源规格、环境变量和探针。
2. **滚动重启**：通过写入 Pod 模板注解触发一次滚动重启，不改变镜像，用于演示或恢复应用实例。
3. **滚动状态展示**：读取 Deployment 状态与条件，展示已更新副本数、就绪副本数、可用副本数及当前阶段（等待控制器同步、滚动更新中、等待 Pod 就绪、已稳定、更新失败、已暂停）。
4. **修订历史**：读取归属于当前 Deployment UID 的 ReplicaSet，按 `deployment.kubernetes.io/revision` 注解展示每个修订版本的镜像、副本、变更说明与创建时间，并标记当前版本。
5. **版本回滚**：选择历史修订版本，将 Deployment 的 Pod 模板恢复为该版本 ReplicaSet 的 Pod 模板，由 Kubernetes 再次执行滚动更新；回滚保留 HPA、Service 和当前副本策略。

### 2.2 不在本次范围

- 金丝雀发布、蓝绿发布、流量切分（需要 Ingress/Service Mesh，超出当前单端口 ClusterIP 平台范围）。
- 修改镜像以外的 Pod 规格（CPU/内存、端口、环境变量等），避免与现有 HPA、商城部署约定冲突。
- 多容器应用的逐容器更新；平台创建的应用和商城组件均为单主容器约定，本次复用「主容器」定义（容器列表首项）。
- 平台数据库化保存发布记录；修订历史完全以 Kubernetes ReplicaSet 为准。

## 3. 设计原则

1. **资源归属校验**：沿用 `ManagedResources` 与 `require_managed`，只操作带 `app.kubernetes.io/managed-by=kubelab` 的 Deployment，拒绝修改非平台资源或正在删除的资源。
2. **遵循现有约定**：普通应用、商城应用都可以使用同一套滚动更新能力；不按应用名称做特殊判断。商城组件的 `KUBELAB_POD_NAME` 等环境变量与就绪探针随模板保留。
3. **最小化补丁**：
   - 更新镜像使用 `application/strategic-merge-patch+json`，只按容器名提交 `image`，避免覆盖资源、环境变量、探针等字段。
   - 补丁携带 `metadata.resourceVersion`，并发修改时由 Kubernetes 返回冲突，不覆盖他人的并行变更。
   - 更新镜像前校验镜像格式（非空、无空白字符），与部署表单使用同一规则；镜像与当前一致时返回 422，不触发无意义的滚动更新。
4. **修订历史以 ReplicaSet 为准**：
   - 只读取 `ownerReferences` 中 `kind=Deployment` 且 `uid` 等于当前 Deployment UID 的 ReplicaSet，排除同名重建前或其它 Deployment 的历史对象。
   - 只接受能解析为正整数的 `deployment.kubernetes.io/revision` 注解，按版本号降序展示。
   - 当前修订版本优先取 Deployment 的 revision 注解，缺失时取历史中的最大版本号。
5. **可追溯的变更说明**：更新镜像、滚动重启和回滚都会在 Pod 模板注解写入 `kubernetes.io/change-cause`（Kubernetes 通用约定），用于在修订历史中展示变更来源。
6. **回滚模板校验**：目标 ReplicaSet 必须归属于当前 Deployment、存在完整 Pod 模板和容器列表；回滚到当前版本返回 409。回滚时复制目标版本 Pod 模板，并写入「回滚到修订版本 N」的变更说明。
7. **不阻断只读页面**：详情页分别读取 HPA 与滚动状态；滚动状态读取失败时只在该面板显示错误，不影响 Deployment、Service、Pod 与事件的展示。

## 4. 模块与数据设计

### 4.1 新增模块 `platform/app/cluster/rollout.py`

与 `app/automation/hpa.py` 对称，提供 `RolloutController(resources)`：

| 方法 | 说明 |
| --- | --- |
| `status(deployment) -> RolloutStatus` | 汇总滚动状态与修订历史，只读 |
| `update_image(deployment, image)` | 校验镜像并补丁主容器镜像，写入变更说明 |
| `restart(deployment)` | 写入 `kubelab.io/restartedAt` 与变更说明，触发滚动重启 |
| `rollback(deployment, revision)` | 校验目标修订版本后，用其 Pod 模板补丁 Deployment |

数据对象：

- `Revision`：`number`、`image`、`desired_replicas`、`ready_replicas`、`change_cause`、`created_at`、`current`。
- `RolloutStatus`：`state`、`desired_replicas`、`updated_replicas`、`ready_replicas`、`available_replicas`、`current_replicas`、`current_revision`、`revisions`、`hint`。

滚动状态判定顺序：

1. Deployment 的 `Progressing=False` 或 `ReplicaFailure=True` 条件 → `更新失败`，提示取条件消息；
2. `spec.paused=True` → `已暂停`；
3. 尚无状态或 `status.observedGeneration < metadata.generation` → `等待控制器同步`；
4. `updatedReplicas == replicas == availableReplicas == spec.replicas` → `已稳定`；
5. `updatedReplicas < spec.replicas` 或 `replicas > updatedReplicas` → `滚动更新中`；
6. 其它（新版本副本已创建但尚未全部就绪/可用）→ `等待 Pod 就绪`。

### 4.2 页面路由 `platform/app/ui/routes.py`

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/apps/{name}` | 详情页新增滚动状态、修订历史和更新表单 |
| POST | `/apps/{name}/image` | 提交新镜像，成功后 303 重定向回详情页 |
| POST | `/apps/{name}/restart` | 触发滚动重启，成功后 303 重定向 |
| POST | `/apps/{name}/rollback` | 提交 `revision` 表单字段回滚，成功后 303 重定向 |

错误处理与现有页面一致：业务错误（422 参数无效、409 冲突、404 版本不存在）回显详情页并保留用户输入的镜像；Kubernetes API 错误经 `api_error` 转换后展示。详情页把「概览与滚动状态」和「Pod 与事件」分为两个自动刷新区域，镜像输入表单位于刷新区域之外，避免实时刷新覆盖正在输入的内容。

### 4.3 页面交互 `platform/app/templates/detail.html`

- 滚动更新面板：状态指标、提示、修订历史表格；非当前版本提供「回滚到此版本」按钮。
- 更新镜像面板：预填当前镜像的输入框、提交按钮、滚动重启按钮，并说明保留副本、资源规格和 HPA 配置。
- 页面顶部提示更新、重启、回滚或首次部署成功信息。

## 5. 错误与边界处理

| 场景 | 处理 |
| --- | --- |
| 镜像为空或包含空白字符 | 422，提示填写不含空格的镜像地址 |
| 新镜像与当前镜像相同 | 422，不提交补丁 |
| Deployment 无容器 | 409，提示缺少可更新的容器 |
| 修订版本不是正整数 | 422 |
| 目标修订版本不存在或被清理 | 404 |
| 回滚到当前版本 | 409 |
| 目标 ReplicaSet 属于其它 Deployment 或不是当前 UID | 非法对象不进入历史，无法选择 |
| 目标版本缺少 Pod 模板或容器 | 409 |
| Deployment 被删除或非平台管理 | 409（`require_managed`） |
| 并发修改导致 resourceVersion 冲突 | 由 Kubernetes 返回 409，经统一错误转换提示 |
| 指标或 ReplicaSet 读取失败 | 仅对应面板显示错误，不阻断详情页其余信息 |

## 6. 测试与验证计划

### 6.1 单元测试 `platform/tests/test_rollout.py`

- 更新镜像：只补丁主容器镜像与变更说明，携带 resourceVersion；拒绝非法镜像和相同镜像。
- 滚动重启：只写模板注解，不修改容器镜像。
- 状态与修订历史：`已稳定`、`滚动更新中`、`等待控制器同步`、`更新失败` 等状态；修订排序、当前版本标记；仅包含当前 Deployment UID 拥有的 ReplicaSet。
- 回滚：只接受归属当前 Deployment 的目标版本；复制其 Pod 模板并写入变更说明；拒绝当前版本、未知版本和缺少模板的对象。

### 6.2 手工联调步骤（本地 Minikube）

1. 部署一个普通应用（例如 `nginx:stable`），确认就绪后进入详情页，看到修订版本 1 与「已稳定」。
2. 在「更新镜像」填入另一可用镜像标签并提交；页面提示已提交，滚动状态依次显示「滚动更新中」「等待 Pod 就绪」「已稳定」。
3. 在修订历史中确认出现新版本与变更说明，旧版本可回滚。
4. 点击旧版本的「回滚到此版本」，观察 Deployment 重新滚动到旧镜像；Service、HPA 配置保持不变。
5. 点击「滚动重启」，确认 Pod 被替换且镜像不变。
6. 运行平台回归测试：在 `platform/` 下执行 `python -m unittest discover -s tests -v`。

## 7. 验收标准

1. 可在应用详情页更新托管应用的镜像，不删除重建 Deployment/Service/HPA，副本数与资源规格保持不变。
2. 更新后可看到 Kubernetes 滚动状态与修订历史，历史仅包含当前 Deployment 的版本。
3. 可回滚到任意非当前历史版本，回滚后由 Kubernetes 执行滚动更新。
4. 可触发滚动重启，镜像不变。
5. 非法镜像、相同镜像、回滚当前版本、不存在的版本均给出明确中文提示且不发起错误写入。
6. 新增单元测试与原有测试全部通过，文档同步更新入口与操作说明。

## 8. 后续可扩展方向

- HPA 与滚动更新的发布窗口控制（`minReadySeconds`、`progressDeadlineSeconds`、`maxSurge`/`maxUnavailable` 表单化）。
- 金丝雀发布与基于 Service 标签的多版本流量切分。
- 手动副本数调整（在未启用 HPA 时直接缩放 Deployment）。
- 多容器应用逐容器镜像更新与历史版本对比。
- 将滚动操作同时暴露为 `/api/v1` JSON 接口，便于脚本自动化。
