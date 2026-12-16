# KubeLab 可观测性

本目录保存本地 Minikube 环境使用的 Prometheus 与 Grafana 声明式清单、抓取配置和 Grafana 看板。设计说明见 [可观测性（Prometheus 指标与 Grafana 看板）设计](../docs/observability.md)。

## 目录

| 路径 | 用途 |
| --- | --- |
| `kustomization.yaml` | Kustomize 入口，生成配置 ConfigMap 并部署全部清单 |
| `manifests/` | `monitoring` 命名空间、RBAC、Prometheus 与 Grafana Deployment/Service |
| `config/prometheus.yml` | Prometheus 抓取配置，通过 Pod 注解发现 `kubelab` 命名空间应用 |
| `config/grafana-datasources.yml` | Grafana 的 Prometheus 数据源 UID 与地址 |
| `config/grafana-dashboards.yml` | Grafana 看板文件 provider |
| `dashboards/kubelab-overview.json` | 「KubeLab 商城可观测性总览」看板 |

## 部署与访问

在仓库根目录执行：

```sh
# 只部署并等待就绪（start-local.py 默认会调用这一步）
python scripts/start-observability.py --context kubelab-local --deploy-only

# 部署并建立本机端口转发（Ctrl+C 结束）
python scripts/start-observability.py --context kubelab-local
```

默认访问地址：

- Grafana：`http://127.0.0.1:3000/`，看板在 `KubeLab` 文件夹中。本地开启匿名只读，管理员账号 `admin / admin`。
- Prometheus：`http://127.0.0.1:9090/`，在 `Status → Targets` 查看 `kubelab-apps` 任务。

端口被占用时使用 `--grafana-port`、`--prometheus-port` 指定其他本机端口。也可以直接执行 `kubectl --context kubelab-local apply -k observability/` 部署清单。

## 抓取约定

商城服务与平台创建的 Pod 模板自动带有：

```yaml
prometheus.io/scrape: "true"
prometheus.io/port: "<容器端口>"
prometheus.io/path: "/metrics"
```

修改 `config/` 或 `dashboards/` 后重新执行部署命令即可；Kustomize 会生成新的 ConfigMap 名称并触发对应 Pod 滚动更新。Prometheus 数据保存在 `emptyDir` 中，Pod 重建后历史数据清空。
