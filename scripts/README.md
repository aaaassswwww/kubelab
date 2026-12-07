# 演示脚本

在 KubeLab 一键部署商城后，等待商品 Pod 就绪，确认 `kubectl --context minikube -n kubelab top pods` 有数据。默认商品 HPA 范围为 1–4 个副本，CPU 目标为 50%。从仓库根目录在 PowerShell 中运行：

```powershell
.\scripts\product-load.ps1 -Concurrency 16 -DurationSeconds 150
```

脚本在 `kubelab` 命名空间创建一个临时 Job，复用商品服务的 Python 镜像。它使用商品 Service 的集群 DNS 地址，对 `/api/products/p1` 持续建立独立 HTTP 连接。结束时输出请求成功数、失败数和每秒成功数，并清理本次 Job。按 Ctrl+C 可提前停止。若直接关闭 PowerShell，Job 会在达到最长运行时间后退出，由 Kubernetes 清理。

在另一个 PowerShell 窗口观察 HPA，或在 KubeLab 打开商品服务的 HPA 页面查看 CPU 用量和副本数：

```powershell
kubectl --context minikube -n kubelab get hpa store-product -w
```

多个副本就绪后，在负载运行期间查看请求日志。匹配带 `load_test` 标记的 HTTP 200，并确认至少两个不同 Pod 收到了请求：

```powershell
kubectl --context minikube -n kubelab logs -l app.kubernetes.io/name=store-product --prefix --tail=100 |
    Select-String 'load_test=.*200 OK'
```

停止负载后继续观察 HPA。按默认缩容行为，副本回落通常需要约 5 分钟的稳定窗口，实际时间随指标采样和调度而变化。

## 本机实测记录

2026-12-07 在 Windows 上的单节点 Minikube 使用 16 个并发持续请求 150 秒。商品 Pod 从 1 个扩至 4 个，四个 Pod 的日志中均出现带有本次标记的 HTTP 200 请求。负载任务记录 107,975 次 HTTP 200、2 次失败，结束后临时 Job 已清理。CPU 下降后，HPA 自动将商品服务缩回 1 个就绪副本。
