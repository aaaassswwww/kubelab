# 应用手动副本伸缩功能说明与设计计划

## 1. 背景与现状

平台在部署应用时可以设置初始副本数，之后也可以配置 CPU HPA 由控制器自动扩缩容。但对于没有启用 HPA 的应用，平台目前没有单独调整期望副本数的入口，只能删除应用后重新部署，或者直接使用 `kubectl scale`。这既无法在页面上演示 Kubernetes Deployment 的手动伸缩能力，也会在重新部署时丢失 Service、HPA 等关联配置。

本次扩展在应用详情页增加「手动调整副本数」能力，并明确处理 Deployment 已有 HPA 时的冲突，避免平台写入被 HPA 控制器覆盖的期望副本数。

## 2. 扩展目标与范围

### 2.1 本次实现

1. **查看副本状态**：详情页读取 Deployment 的期望、当前、就绪和可用副本数。
2. **手动调整期望副本数**：对没有被 HPA 管理的平台应用，提交新的正整数副本数，平台只修改 Deployment 的 `spec.replicas`，由 Kubernetes 创建或回收 Pod。
3. **保留关联资源**：调整副本数不删除重建 Deployment、Service 或 HPA，不修改镜像、容器端口、资源规格、环境变量、探针和发布策略。
4. **HPA 冲突保护**：发现任何指向当前 Deployment 的 HPA（包括名称与 Deployment 不同的 HPA）时，展示提示并拒绝手动修改副本数，防止 HPA 随后覆盖手动缩放结果。

### 2.2 不在本次范围

- 删除或暂停 HPA；如需手动伸缩已启用 HPA 的应用，请先在集群中移除对应 HPA。
- 缩容到 0 个副本；本次保持与部署表单一致，目标副本数为正整数。
- 修改 HPA 的最小、最大副本数或 CPU 目标使用率；这部分继续由 HPA 页面负责。
- 提供独立的 JSON 伸缩接口；本次先完成页面入口和控制器。

## 3. 设计原则

1. **资源归属校验**：沿用 `require_managed`，只操作带 `app.kubernetes.io/managed-by=kubelab` 标签、未处于删除中的 Deployment。
2. **最小化补丁**：使用战略合并补丁只提交 `metadata.resourceVersion` 与 `spec.replicas`，避免覆盖 Deployment 的其它字段。
3. **并发修改保护**：补丁携带读取时的 `resourceVersion`，如果期间有其它修改，Kubernetes 返回冲突，由统一错误处理提示用户刷新重试。
4. **与 HPA 互斥**：通过列出命名空间中的 HPA，检查 `spec.scaleTargetRef` 是否指向当前 Deployment 且 `kind=Deployment`。发现任何匹配 HPA 即返回 409，错误信息包含 HPA 名称。
5. **无变化不写入**：提交的副本数与当前期望副本数相同时返回 422，避免无意义的 API 写入。
6. **独立错误隔离**：详情页读取副本状态失败时只在该面板显示警告，不影响 Deployment、Service、HPA、滚动更新等其它区域展示。

## 4. 模块与数据设计

### 4.1 新增模块 `platform/app/cluster/scaling.py`

提供 `ScaleController(resources)`：

| 方法 | 说明 |
| --- | --- |
| `status(deployment) -> ScaleStatus` | 读取 Deployment 副本状态并检测是否有 HPA 控制该应用 |
| `scale(deployment, replicas)` | 校验副本数、HPA 冲突和资源归属后，补丁 `spec.replicas` |

数据对象 `ScaleStatus`：

- `desired_replicas`：Deployment 期望副本数，`spec.replicas` 缺失时按 Kubernetes 默认值 1 处理。
- `current_replicas`：当前 Pod 总数。
- `ready_replicas`：就绪副本数。
- `available_replicas`：可用副本数。
- `hpa_name`：控制该应用的 HPA 名称；为空表示可以手动伸缩。
- `hint`：HPA 控制时的可读提示。

校验规则：

- `replicas` 必须是非布尔整数，范围为 `1`–`2147483647`，否则返回 422。
- 存在 HPA 时返回 409，不提交补丁。
- 与当前期望副本数相同返回 422。
- 补丁格式：

```json
{
  "metadata": {"resourceVersion": "<当前版本>"},
  "spec": {"replicas": 3}
}
```

### 4.2 页面路由 `platform/app/ui/routes.py`

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/apps/{name}` | 详情页显示副本伸缩面板和操作入口 |
| POST | `/apps/{name}/scale` | 提交 `replicas` 表单字段，成功后 303 重定向 |

- 表单提交的副本数先解析为整数；解析失败、范围不合法或与当前值相同时返回详情页并显示错误。
- 错误回显保留用户填写的副本数文本，方便修正。
- 成功后重定向到 `/apps/{name}?scaled=新副本数`，页面显示成功提示。
- 与滚动更新表单一样，伸缩表单位于自动刷新区域之外，避免实时刷新覆盖用户输入。

### 4.3 页面交互 `platform/app/templates/detail.html`

- 详情页新增「手动调整副本数」面板。
- 未启用 HPA 时显示期望、就绪副本数以及副本数输入框和「调整副本数」按钮。
- 检测到 HPA 时显示 HPA 名称和说明，不渲染提交表单。
- 读取副本状态失败时在该面板显示警告。

## 5. 错误与边界处理

| 场景 | 处理 |
| --- | --- |
| 副本数为空、非整数或小于 1 | 422，提示副本数须为正整数 |
| 副本数超过 Kubernetes 有符号 32 位整数上限 | 422 |
| 副本数等于当前期望副本数 | 422，不提交补丁 |
| 应用存在 HPA 控制 | 409，提示包含 HPA 名称，不提交补丁 |
| Deployment 非平台管理或正在删除 | 409（`require_managed`） |
| 并发修改导致 `resourceVersion` 冲突 | Kubernetes 返回 409，经统一错误转换提示 |
| 读取 HPA 或 Deployment 失败 | 在伸缩面板显示警告，不影响详情页其余部分 |

## 6. 测试与验证计划

### 6.1 单元测试 `platform/tests/test_scaling.py`

- 读取副本状态：正确汇总期望、当前、就绪、可用副本数。
- 检测 HPA：即使 HPA 名称与 Deployment 不同，只要目标指向当前 Deployment，也返回 HPA 名称与提示。
- 调整副本数：只提交 `metadata.resourceVersion` 与 `spec.replicas`，使用战略合并补丁。
- 拒绝无效输入、相同副本数、HPA 控制、非管理 Deployment；被拒绝时不调用补丁 API。

### 6.2 手工联调步骤

1. 部署一个未配置 HPA 的平台应用（例如 2 个副本）。
2. 在详情页「手动调整副本数」将副本数改为 1 或 3，确认 Deployment 期望副本数变化，Service 和镜像保持不变。
3. 配置 HPA 后返回详情页，确认伸缩面板显示 HPA 控制提示且不再提供提交表单。
4. 尝试提交非法副本数、相同副本数，确认给出明确提示。
5. 在 `platform/` 下执行 `python -m unittest discover -s tests -v`。

## 7. 验收标准

1. 未启用 HPA 的平台应用可以在详情页修改期望副本数，且不会删除重建 Deployment 或 Service。
2. 调整副本数不改变镜像、端口、资源规格、环境变量、探针和发布策略。
3. 已启用 HPA 时明确提示并拒绝手动伸缩，不提交会与 HPA 竞争的补丁。
4. 非法副本数和相同副本数返回明确中文提示。
5. 新增单元测试与原有测试全部通过，相关文档同步更新。

## 8. 后续可扩展方向

- 在页面中停用或删除 HPA，以便从自动扩缩容切换回手动伸缩。
- 支持缩容到 0 个副本的暂停/恢复语义。
- 增加 `/api/v1/apps/{name}/scale` JSON 接口供脚本调用。
- 展示伸缩历史事件与每个 Pod 的调度变化。
