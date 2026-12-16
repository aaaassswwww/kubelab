# 可观测性 扩展模块

负责平台中的监控组件状态查询与「监控看板」页面，对应集群 `monitoring` 命名空间中的 Prometheus 与 Grafana。清单、抓取配置和 Grafana 看板位于仓库根目录的 [`observability/`](../../../observability/README.md)，部署脚本为 [`scripts/start-observability.py`](../../../scripts/start-observability.py)。

## 已提供的接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/observability` | 监控看板页面：组件部署与就绪状态、本机访问说明、指标目录 |
| GET | `/api/v1/observability` | 返回与页面相同的 JSON 状态，并附带本机 Grafana/Prometheus 地址 |

JSON 响应包含 `namespace`、`context`、`deployed`、`ready`、`components` 和 `links`。`deployed` 表示任意组件已部署，`ready` 表示两个组件都已部署且就绪副本数大于 0。命名空间不存在时返回未部署状态，而不是报错。

## 环境变量

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `KUBELAB_KUBE_CONTEXT` | `minikube` | 页面展示的本机端口转发命令所使用的上下文（与 `resources.context` 一致） |
| `KUBELAB_GRAFANA_URL` | `http://127.0.0.1:3000/` | 页面和 JSON 中 Grafana 链接地址 |
| `KUBELAB_PROMETHEUS_URL` | `http://127.0.0.1:9090/` | 页面和 JSON 中 Prometheus 链接地址 |

## 行为说明

- 状态查询在 `status.py` 的 `ObservabilityController` 中实现，仅读取 `monitoring` 命名空间内的 Deployment 与 Service，不创建或修改资源。
- 命名空间、Deployment 或 Service 返回 404 时按未部署处理；其他 Kubernetes API 错误（如权限不足）会在页面和 JSON 接口中返回对应错误信息与状态码。
- 资源部署通过 `kubectl apply -k observability/` 完成，手动部署或升级后重新运行脚本即可。监控资源不带 `app.kubernetes.io/managed-by=kubelab` 标签，平台的应用列表和清理操作不会处理它们。

从 `platform/` 执行 `python -m unittest discover -s tests -v` 运行包含可观测性页面与清单校验在内的测试。设计文档见 [可观测性（Prometheus 指标与 Grafana 看板）](../../../docs/observability.md)。
