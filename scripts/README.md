# 演示脚本

`start-observability.py` 用于部署 Prometheus 与 Grafana 并转发本机端口：

```sh
# 部署或刷新清单并等待就绪（start-local.py 默认自动执行）
python scripts/start-observability.py --context kubelab-local --deploy-only

# 部署后保持端口转发，Ctrl+C 结束
python scripts/start-observability.py --context kubelab-local
```

默认本机 Grafana 为 `http://127.0.0.1:3000/`、Prometheus 为 `http://127.0.0.1:9090/`，可用 `--grafana-port`、`--prometheus-port` 修改。看板说明见[可观测性设计](../docs/observability.md)。

在 KubeLab 一键部署商城后，等待商品 Pod 就绪。打开商品服务详情或 HPA 页面，点击「开始压力测试」。网页使用 16 并发持续 50 秒，期间可以点「停止压力测试」。集群中的指标、副本或负载任务发生变化时，页面会实时更新，也可以暂停推送。默认商品 HPA 范围为 1–4 个副本，CPU 目标为 50%。

[一键启动脚本](../README.md#本地运行平台)将演示集群的 Metrics Server 采样间隔设为 15 秒，便于在 50 秒负载期间观察 CPU 变化和扩容。其他集群的页面显示会跟随其指标采样频率和 HPA 调和周期。

也可以从仓库根目录在 PowerShell 中运行同样的负载：

```powershell
.\scripts\product-load.ps1 -Context kubelab-local -Concurrency 16 -DurationSeconds 50
```

两种入口都在 `kubelab` 命名空间创建临时 Job，复用商品服务的 Python 镜像，并通过商品 Service 的集群 DNS 地址向 `/api/products/p1` 建立独立 HTTP 连接。网页任务完成后会保留状态约两分钟，随后由 Kubernetes 清理。PowerShell 脚本打印请求统计后清理 Job，也可按 Ctrl+C 提前停止。

网页压测结束后，商品详情和 HPA 页面会显示「最近一次压测的流量分布」，包括成功总数、失败总数、归属未识别的成功数及各应答 Pod 的成功数。PowerShell 的日志末尾也包含相同的结构化数据。使用旧商品镜像或没有注入 Pod 名的旧部署时，成功请求会计入未识别数。要启用分 Pod 统计，重新构建商品镜像，在应用管理中删除旧的 `store-product`，再一键部署商城补齐商品组件。

在另一个 PowerShell 窗口观察 HPA，或在 KubeLab 打开商品服务的 HPA 页面查看 CPU 用量和副本数：

```powershell
kubectl --context kubelab-local -n kubelab get hpa store-product -w
```

多个副本就绪后，在负载运行期间查看请求日志。匹配带 `load_test` 标记的 HTTP 200，并确认至少两个不同 Pod 收到了请求：

```powershell
kubectl --context kubelab-local -n kubelab logs -l app.kubernetes.io/name=store-product --prefix --tail=100 |
    Select-String 'load_test=.*200 OK'
```

停止负载后继续观察 HPA。按默认缩容行为，副本回落通常需要约 5 分钟的稳定窗口，实际时间随指标采样和调度而变化。

## 本机实测记录

网页 50 秒压测使用 16 并发和 15 秒的指标采样间隔。从 1 个就绪副本开始，点击按钮约 41 秒后观测到 4 个就绪副本。Job 正常结束，记录 32,611 次 HTTP 200 和 2 次请求失败。

2026-12-07 在 Windows 上的单节点 Minikube 使用 16 个并发持续请求 150 秒。商品 Pod 从 1 个扩至 4 个，四个 Pod 的日志中均出现带有本次标记的 HTTP 200 请求。负载任务记录 107,975 次 HTTP 200、2 次失败，结束后临时 Job 已清理。CPU 下降后，HPA 自动将商品服务缩回 1 个就绪副本。
