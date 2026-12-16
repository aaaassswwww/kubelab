# KubeLab

KubeLab 是面向本地 Minikube 的轻量级 Kubernetes 应用管理平台。本仓库包含平台代码，以及商品、订单、库存三个商城示例服务。

平台首页展示集群状态，管理后台支持部署、查看、访问和清理应用，也提供 CPU HPA 配置、应用镜像滚动更新与版本回滚、手动副本伸缩、滚动发布策略配置、商城一键部署以及 Prometheus 指标和 Grafana 看板。页面操作见[管理后台操作说明](platform/app/ui/README.md)，程序调用见[集群 JSON 接口](platform/app/cluster/README.md)，滚动更新设计见[滚动更新与版本回滚](docs/rolling-update.md)，手动伸缩设计见[应用手动副本伸缩](docs/manual-scaling.md)，发布策略设计见[滚动发布策略配置](docs/rollout-strategy.md)，可观测性设计见[可观测性（Prometheus 指标与 Grafana 看板）](docs/observability.md)。

## 目录

| 路径 | 主要负责人 | 用途 |
| --- | --- | --- |
| `platform/app/ui/`、`platform/app/templates/` | 组员 1 | 平台页面、表单和页面交互 |
| `platform/app/cluster/` | 组员 2 | 集群连接、Deployment、Service、Pod 和节点的基础操作、删除、滚动更新、手动副本伸缩及发布策略配置 |
| `platform/app/automation/` | 组员 3 | HPA、一键部署商城、失败重试、应用访问入口和商城验收报告 |
| `platform/app/observability/`、`observability/` | 可观测性扩展 | 平台监控页面、Prometheus/Grafana 清单与看板 |
| `examples/store/product/`、`examples/store/inventory/` | 组员 4 | 商品与库存服务及镜像 |
| `examples/store/order/` | 组员 5 | 订单服务、跨服务调用和简易下单页面 |
| `scripts/` | 组员 4 | 商品服务的演示负载脚本 |
| `docs/interfaces.md` | 组员 4、5 共同维护 | 三个商城服务的接口契约；组员 3 参与确认部署参数 |

`platform/app/main.py` 是平台的共同入口；需要接入新模块时由相关负责人协调修改。平台依赖文件和项目说明也由相关负责人共同维护。目录负责人负责实现和检查对应功能，跨模块联调由涉及的组员共同完成。

## 本地运行平台

安装 Python 3.12、Minikube、`kubectl` 和 Minikube 所用驱动。在仓库根目录执行一键启动脚本。

```sh
python scripts/start-local.py
```

脚本启动独立的 `kubelab-local` profile，配置 15 秒指标采样，构建商城镜像，部署 `monitoring` 命名空间中的 Prometheus 与 Grafana，安装 Python 依赖并在 `127.0.0.1:8000` 启动平台。macOS/Linux 可用 `python3`，Windows 可用 `py -3.12`。通过 `--profile`、`--driver` 和 `--port` 指定启动参数；离线环境可加 `--skip-observability` 跳过监控组件部署。按 Ctrl+C 退出后台，集群可用 `minikube -p kubelab-local stop` 停止。

打开平台的「商城示例」部署三个服务。重新执行脚本后，已运行的商城 Pod 仍使用当前镜像。如需重建这些 Pod，先通过平台清理商城应用，再一键部署。升级前已部署的商城 Pod 需要清理并重新一键部署，才会带上 Prometheus 抓取注解。

监控安装或就绪检查失败时，启动脚本会继续启动商城平台。终端和「监控看板」显示监控失败原因。修复后可单独运行监控脚本。

需要查看看板时，在另一个终端运行以下命令部署或刷新监控清单并建立本机端口转发，然后打开 `http://127.0.0.1:3000/` 进入「KubeLab 商城可观测性总览」：

```sh
python scripts/start-observability.py --context kubelab-local
```

也可以从平台左侧「监控看板」查看组件状态和访问说明。监控清单位于 `observability/`，可使用 `kubectl apply -k observability/` 部署。

### 手动启动

在 `platform` 目录创建虚拟环境，安装依赖，然后启动：

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --reload --port 8000
```

浏览器打开 `http://127.0.0.1:8000/`，健康检查地址为 `/healthz`。Linux/macOS 可将虚拟环境激活命令改为 `source .venv/bin/activate`。

在 Minikube 上演示 HPA 和商城前，请先启动集群、开启指标服务并构建三个镜像。步骤和联调接口见[自动化模块说明](platform/app/automation/README.md)。

在「商城示例 → 商城验收」可以检查三个 Service 的就绪端点，运行商品压测、观察 HPA，并导出 Markdown 验收报告。操作和字段口径见[商城验收报告](docs/store-acceptance.md)。

## 本地运行商城服务

每个服务各有依赖和入口。进入相应目录后安装 `requirements.txt`，使用 `python -m uvicorn app.main:app --reload --port <端口>` 启动。商品、库存、订单默认对应 8001、8002、8003 端口。模拟下单流程见[商城示例](examples/store/README.md)，扩缩容演示见[负载脚本说明](scripts/README.md)。

## 协作约定

1. 开发前先在 [`docs/interfaces.md`](docs/interfaces.md) 确定三个服务的接口、端口和健康检查约定。
2. 平台创建的 Kubernetes 资源统一放在 `kubelab` 命名空间，归属标签为 `app.kubernetes.io/managed-by=kubelab`。按应用关联资源时使用 `app.kubernetes.io/name=<应用名称>`。
3. 用户应用的镜像必须事先可被 Minikube 获取；平台不构建用户镜像。
4. 不要提交本机 kubeconfig、密钥、虚拟环境或生成的日志。

完整功能范围与验收标准见需求书。
