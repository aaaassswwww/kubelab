# 集群资源管理 组员 2

负责集群连接、Deployment、Service、Pod、节点的基础创建与查询，以及单个、批量和全部清理时的资源删除逻辑。平台管理的资源使用 `app.kubernetes.io/managed-by=kubelab` 与 `app.kubernetes.io/name=<应用名>` 标识。

## 已提供的 JSON 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/v1/cluster` | 集群、节点、Pod 和应用概览 |
| GET | `/api/v1/cluster/nodes` | 节点状态 |
| GET | `/api/v1/cluster/pods` | 平台管理的 Pod；可用 `?app=<名称>` 筛选 |
| GET | `/api/v1/apps` | 平台管理的应用列表 |
| GET | `/api/v1/apps/{name}` | 应用详情、Pod 及近期事件 |
| POST | `/api/v1/apps` | 创建普通单端口 HTTP 应用 |
| DELETE | `/api/v1/apps/{name}` | 删除单个应用及关联 Service/HPA |
| POST | `/api/v1/apps/bulk-delete` | 批量删除，须传 `confirm: true` |
| POST | `/api/v1/apps/clear` | 清理全部平台应用，须传 `confirm: true` |

创建应用的 JSON 示例：

```json
{"name":"demo","image":"nginx:stable","container_port":80,"replicas":1}
```

普通应用默认标记为本机可访问。平台创建 `ClusterIP` Service，组员 3 的访问模块负责按标记建立本机访问入口。创建成功表示 Kubernetes 已接受资源，Pod 达到 Ready 需要继续查看状态。新创建的 Deployment Pod 模板包含 `prometheus.io/scrape=true`、`prometheus.io/port=<容器端口>` 和 `prometheus.io/path=/metrics` 注解，供 Prometheus 自动发现；详见[可观测性设计](../../../docs/observability.md)。

批量删除返回每个应用的结果。若某个 Service 或 HPA 删除失败，该应用的 Deployment 会保留，便于重试。删除前核对资源标签及指向该 Deployment 的归属关系；不会删除无归属标识的同名资源。商城一键部署继续复用 `resources.py` 中的基础接口。

## 滚动更新与修订历史

`rollout.py` 提供 `RolloutController`，负责应用详情页的滚动更新、滚动重启和版本回滚。它只修改平台管理的 Deployment：更新镜像使用战略合并补丁只替换主容器镜像；修订历史按 `deployment.kubernetes.io/revision` 读取归属于当前 Deployment UID 的 ReplicaSet；回滚复制目标版本的 Pod 模板。所有补丁携带 `resourceVersion`，并保留 Service、HPA、副本数、资源规格与环境变量。设计细节见 [滚动更新设计](../../../docs/rolling-update.md)。

`rollout.py` 同时提供 `RolloutPolicy` 与 `RolloutController.policy()` / `configure_policy()`，用于查看和配置 RollingUpdate 策略的 `maxSurge`、`maxUnavailable`、`minReadySeconds`、`progressDeadlineSeconds`。参数支持非负整数或 0–100% 百分比并校验组合约束，只补丁策略字段和资源版本，不修改 Pod 模板、副本数或 Service/HPA。非 RollingUpdate 策略只读。设计细节见 [滚动发布策略设计](../../../docs/rollout-strategy.md)。

## 手动副本伸缩

`scaling.py` 提供 `ScaleController`，负责应用详情页的手动副本数调整。`status()` 汇总 Deployment 副本状态并检测任意指向该应用的 HPA；`scale()` 只补丁 `spec.replicas` 与 `metadata.resourceVersion`，不修改镜像、资源规格、Service 和发布策略。检测到 HPA 或副本数非法、与当前相同时拒绝写入。设计细节见 [手动副本伸缩设计](../../../docs/manual-scaling.md)。
