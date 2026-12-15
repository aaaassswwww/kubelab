# 滚动发布策略配置功能说明与设计计划

## 1. 背景与现状

平台已经支持镜像滚动更新、滚动重启和版本回滚。Deployment 使用 Kubernetes 默认的 RollingUpdate 策略参数：`maxSurge=25%`、`maxUnavailable=25%`、`minReadySeconds=0`、`progressDeadlineSeconds=600`。这些参数决定了滚动更新期间最多可以额外创建多少 Pod、允许多少 Pod 不可用、新 Pod 需要保持就绪多久才算可用，以及多久没有进展会判定失败。

目前这些参数只能通过 `kubectl patch` 修改，页面上既无法查看也无法调整，不利于演示滚动更新速度、可用性与发布失败判定之间的关系。本次扩展在应用详情页增加发布策略的查看和配置能力。

## 2. 扩展目标与范围

### 2.1 本次实现

1. **查看发布策略**：详情页展示当前 Deployment 的策略类型、`maxSurge`、`maxUnavailable`、`minReadySeconds` 和 `progressDeadlineSeconds`。
2. **修改 RollingUpdate 参数**：支持修改 `maxSurge`、`maxUnavailable`（非负整数或 0–100% 百分比），以及 `minReadySeconds`、`progressDeadlineSeconds`（非负整数秒/正整数秒）。
3. **保留现有配置**：只补丁发布策略相关字段，不改变镜像、副本数、资源规格、环境变量、探针、Service 或 HPA。
4. **参数校验**：提交前校验格式、范围、两者不能同时为 0、`progressDeadlineSeconds` 必须大于 `minReadySeconds`，并与当前配置比较避免无意义写入。
5. **非 RollingUpdate 策略只读**：如果现有 Deployment 使用 Recreate 或其它策略，页面展示当前策略但不能通过本功能修改，控制器返回明确错误。

### 2.2 不在本次范围

- 切换策略类型（例如从 RollingUpdate 切换为 Recreate）。
- 修改 `revisionHistoryLimit`、`paused` 等其它 Deployment 字段。
- 金丝雀发布、蓝绿发布或流量切分。
- 提供独立的 JSON 策略配置接口；本次先完成页面入口和控制器。

## 3. 设计原则

1. **资源归属校验**：沿用 `require_managed`，只操作带 `app.kubernetes.io/managed-by=kubelab` 标签、未处于删除中的 Deployment。
2. **最小化补丁**：使用战略合并补丁只修改 `spec.strategy`、`spec.minReadySeconds`、`spec.progressDeadlineSeconds` 和 `metadata.resourceVersion`。
3. **并发修改保护**：补丁携带读取时的 `resourceVersion`，并发修改时由 Kubernetes 返回冲突，避免覆盖他人的并行变更。
4. **统一参数归一化**：
   - 接受整数或整数字符串（例如 `1`、`"2"`）表示副本数。
   - 接受 `0%`–`100%` 的百分比字符串（例如 `"25%"`），去除首尾空白并归一化为 `数字%`。
   - 拒绝负数、小数、空字符串、非数字文本和超过 Kubernetes 32 位整数上限的值。
   - `maxSurge` 与 `maxUnavailable` 不能同时为 0（包括 `0`、`0%` 的任意组合）。
   - `minReadySeconds` 范围为 `0`–`2147483647`；`progressDeadlineSeconds` 范围为 `1`–`2147483647` 且必须大于 `minReadySeconds`。
5. **默认值读取**：Deployment 未显式设置策略参数时，按 Kubernetes 默认值展示：RollingUpdate、`25%`、`25%`、`0` 秒、`600` 秒。
6. **无变化不写入**：归一化后的配置与当前策略完全相同时返回 422，不提交补丁。
7. **独立错误隔离**：详情页读取发布策略失败时只在该面板显示警告，不影响滚动更新、HPA 和 Pod 信息展示。

## 4. 模块与数据设计

### 4.1 扩展 `platform/app/cluster/rollout.py`

新增数据对象 `RolloutPolicy`：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `max_surge` | `"25%"` | 滚动更新时允许超出期望副本的最大数量或百分比，归一化为 `int` 或 `"N%"` |
| `max_unavailable` | `"25%"` | 滚动更新时允许不可用的最大数量或百分比，归一化为 `int` 或 `"N%"` |
| `min_ready_seconds` | `0` | 新 Pod 就绪后保持多久才视为可用 |
| `progress_deadline_seconds` | `600` | 滚动更新无进展的判定超时 |
| `strategy_type` | `"RollingUpdate"` | 当前策略类型，读取时展示，配置时仅支持 RollingUpdate |

`RolloutController` 新增方法：

| 方法 | 说明 |
| --- | --- |
| `policy(deployment) -> RolloutPolicy` | 读取当前 Deployment 策略并归一化展示；字段缺失时使用默认值 |
| `configure_policy(deployment, policy)` | 校验策略类型与参数后，补丁 Deployment 发布策略字段 |

配置补丁格式：

```json
{
  "metadata": {"resourceVersion": "<当前版本>"},
  "spec": {
    "strategy": {
      "type": "RollingUpdate",
      "rollingUpdate": {
        "maxSurge": 1,
        "maxUnavailable": "50%"
      }
    },
    "minReadySeconds": 5,
    "progressDeadlineSeconds": 120
  }
}
```

提交内容使用 `application/strategic-merge-patch+json`，不包含 Pod 模板，因此不会触发新的容器版本。

### 4.2 页面路由 `platform/app/ui/routes.py`

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/apps/{name}` | 详情页展示发布策略和配置表单 |
| POST | `/apps/{name}/strategy` | 提交策略表单字段并保存，成功后 303 重定向 |

- 表单字段：`max_surge`、`max_unavailable`、`min_ready_seconds`、`progress_deadline_seconds`。
- 秒数字段先解析为整数；解析失败、参数校验失败或保存失败时返回详情页显示错误，并保留用户提交的原始字段。
- 成功后重定向到 `/apps/{name}?policy_saved=1`，页面显示成功提示。
- 策略表单位于自动刷新区域之外，避免实时刷新覆盖正在编辑的输入。

### 4.3 页面交互 `platform/app/templates/detail.html`

- 在「滚动更新与修订历史」附近新增「滚动发布策略」只读展示面板，显示当前策略类型及四个参数。
- 新增「配置发布策略」表单面板，仅在当前策略为 RollingUpdate 且读取成功时显示；非 RollingUpdate 或读取失败时给出说明。
- 表单说明提示 `maxSurge`/`maxUnavailable` 支持整数或 0–100% 百分比、两者不能同时为 0，以及 `progressDeadlineSeconds` 必须大于 `minReadySeconds`。

## 5. 错误与边界处理

| 场景 | 处理 |
| --- | --- |
| `maxSurge` / `maxUnavailable` 为空、负数、小数、非数字或百分比超过 100% | 422，提示格式要求 |
| `maxSurge` 与 `maxUnavailable` 同时为 0（含 `0%`） | 422 |
| `minReadySeconds` 为负数、非整数或越界 | 422 |
| `progressDeadlineSeconds` 非正整数、越界或不大于 `minReadySeconds` | 422 |
| 保存值与当前策略完全相同 | 422，不提交补丁 |
| 当前策略不是 RollingUpdate | 409，提示仅支持 RollingUpdate 策略 |
| Deployment 非平台管理或正在删除 | 409（`require_managed`） |
| 并发修改导致 `resourceVersion` 冲突 | Kubernetes 返回 409，经统一错误转换提示 |
| 读取策略失败 | 在对应面板显示警告，不影响详情页其余信息 |

## 6. 测试与验证计划

### 6.1 单元测试 `platform/tests/test_strategy.py`

- 读取策略：无显式策略时返回 Kubernetes 默认值；显式设置时返回归一化后的整数/百分比与秒数；Recreate 策略能正确识别。
- 保存策略：只补丁 `strategy`、`minReadySeconds`、`progressDeadlineSeconds` 和 `resourceVersion`，使用战略合并补丁。
- 参数校验：拒绝负数、非法百分比、同时为 0、进度超时小于等于最小就绪时间、非整数等。
- 冲突与边界：相同配置、Recreate 策略、非管理 Deployment 均被拒绝且不提交补丁。

### 6.2 手工联调步骤

1. 部署一个平台应用，进入详情页确认默认发布策略显示为 RollingUpdate、`25%`、`25%`、`0` 秒、`600` 秒。
2. 将 `maxSurge` 改为 `1`、`maxUnavailable` 改为 `0%`、`minReadySeconds` 改为 `2`、`progressDeadlineSeconds` 改为 `60` 并保存，确认详情页显示新值且镜像、副本数、Service、HPA 不变。
3. 触发镜像更新或滚动重启，观察策略参数生效；可尝试非法组合确认提示。
4. 在 `platform/` 下执行 `python -m unittest discover -s tests -v`。

## 7. 验收标准

1. 详情页可以查看当前 Deployment 的发布策略参数和策略类型。
2. 对 RollingUpdate 策略的应用可以保存合法的四个参数，且不会修改镜像、副本数、资源规格、Service 或 HPA。
3. 非法参数、相同配置和非 RollingUpdate 策略均有明确中文提示且不发起错误写入。
4. 策略修改使用 `resourceVersion` 保护并发更新。
5. 新增单元测试与原有测试全部通过，相关文档同步更新。

## 8. 后续可扩展方向

- 支持在 RollingUpdate 与 Recreate 之间切换策略类型。
- 将策略参数纳入应用部署表单和商城部署默认值。
- 提供发布窗口历史记录与不同参数下的滚动过程对比。
- 增加 `/api/v1/apps/{name}/strategy` JSON 接口。
