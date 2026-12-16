# KubeLab 商城验收报告

商城验收页汇集选题六演示中的服务发现、CPU 自动伸缩和商品请求分布。组员 3 可在部署商城后运行验收流程，把现场读数导出为 Markdown。

## 演示步骤

1. 启动平台，开启集群的 Metrics Server，在「商城示例」一键部署商城。等待商品、库存、订单的 Pod 就绪。
2. 点击「商城验收」。检查三个服务的集群内地址、Deployment 就绪副本和 Service 就绪端点。页面每 5 秒尝试刷新一次，也可以点击「刷新状态」。
3. 点击「开始压力测试」。网页以 16 并发运行 50 秒，商品请求从集群内访问 Service。观察 HPA 当前 CPU 利用率、CPU 目标和就绪／期望副本。如果 CPU 持续超过目标，观察新增 Pod 变为就绪后是否开始接收请求。
4. 压测完成后查看成功、失败和各应答 Pod 的请求数。保持当前页面打开可以继续等待自动缩容并更新观测。点击「导出 Markdown」下载 `kubelab-store-acceptance-YYYY-MM-DD.md`。

## 报告字段

| 内容 | 数据来源与口径 |
| --- | --- |
| 服务发现 | 显示当前集群、命名空间、UTC 时间，以及三个 Service 的 DNS 和端口。就绪副本来自 Deployment，就绪端点来自 Service 对应的 EndpointSlice。按 Pod UID 去重，无 Pod 引用时按地址计数。 |
| 商品伸缩 | CPU 利用率使用 HPA 的 `averageUtilization`，分母是 Pod 的 CPU request。报告记录实际观测到的首个就绪副本数、峰值就绪副本数、最近就绪／期望副本数、最高 CPU 利用率以及观测时段。采样间隔内的变化可能未出现在报告中。 |
| 本轮压测 | Job UID 区分每次运行。请求统计来自本轮 Job 日志。应答 Pod 取自商品响应头 `X-Kubelab-Pod`，旧镜像缺少该响应头时，成功请求计入「未识别 Pod」。各 Pod 的成功数加上未识别 Pod 的成功数等于成功总数。 |

就绪端点为零时直接显示 `0`。缺少资源、权限不足或读取失败时显示诊断，并用 `—` 表示无法取得的值。受限 kubeconfig 需要目标命名空间内的 `discovery.k8s.io/endpointslices` 列表权限。快照 GET 只读取集群，压测沿用商城页面已有的 Job 控制入口。 [Kubernetes EndpointSlice 文档](https://kubernetes.io/docs/concepts/services-networking/endpoint-slices/)

## 观测范围

- 开始前可以导出服务发现快照。压测取消或 Job 日志不可读时，报告保留当前任务状态和已经取得的字段。
- Job 所属 Deployment 的 UID 与 HPA 快照一致时才纳入本轮伸缩观测。新 Job 清空上一轮观测。已经读到的压测结果在 Job 被 Kubernetes 清理后仍可从本页导出。
- HPA 的观测历史保存在当前浏览器页面。打开页面时若 Job 已完成，可读取仍在保留期内的压测结果；从开始到结束的 HPA 观测需要在现有页面完成。保存报告后可以离线查看。
