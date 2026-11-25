# KubeLab

KubeLab 是面向本地 Minikube 的轻量级 Kubernetes 应用管理平台。本仓库包含平台代码，以及商品、订单、库存三个商城示例服务。

当前是**项目骨架**：平台首页和四个服务的健康检查入口可以运行；部署、HPA、一键部署、商城业务接口等功能仍需按需求书开发。首页不会把尚未实现的集群功能显示为已完成。

## 目录

| 路径 | 主要负责人 | 用途 |
| --- | --- | --- |
| `platform/app/ui/`、`platform/app/templates/` | 组员 1 | 平台页面、表单和页面交互 |
| `platform/app/cluster/` | 组员 2 | 集群连接、Deployment、Service、Pod 和节点的基础操作及删除 |
| `platform/app/automation/` | 组员 3 | HPA、一键部署商城、失败重试和应用访问入口 |
| `examples/store/product/`、`examples/store/inventory/` | 组员 4 | 商品与库存服务及镜像 |
| `examples/store/order/` | 组员 5 | 订单服务、跨服务调用和简易下单页面 |
| `scripts/` | 组员 4 | 商品服务的演示负载脚本 |
| `docs/interfaces.md` | 组员 4、5 共同维护 | 三个商城服务的接口契约；组员 3 参与确认部署参数 |

`platform/app/main.py` 是平台的共同入口；需要接入新模块时由相关负责人协调修改。平台依赖文件和项目说明也由相关负责人共同维护。目录负责人负责实现和检查对应功能，跨模块联调由涉及的组员共同完成。

## 本地运行平台

在 `platform` 目录创建虚拟环境，安装依赖，然后启动：

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --reload --port 8000
```

浏览器打开 `http://127.0.0.1:8000/`，健康检查地址为 `/healthz`。Linux/macOS 可将虚拟环境激活命令改为 `source .venv/bin/activate`。

## 本地运行商城服务

每个服务各有依赖和入口。进入相应目录后安装 `requirements.txt`，使用 `python -m uvicorn app.main:app --reload --port <端口>` 启动。建议商品、库存、订单服务分别使用 8001、8002、8003 端口，避免本地开发时冲突。当前各服务只提供 `/healthz`；业务接口由负责的组员实现。

## 协作约定

1. 开发前先在 [`docs/interfaces.md`](docs/interfaces.md) 确定三个服务的接口、端口和健康检查约定。
2. 平台创建的 Kubernetes 资源统一放在 `kubelab` 命名空间，并加上统一归属标签。具体标签在资源管理模块落地时确定。
3. 用户应用的镜像必须事先可被 Minikube 获取；平台不构建用户镜像。
4. 不要提交本机 kubeconfig、密钥、虚拟环境或生成的日志。

完整功能范围与验收标准见需求书。Git 仓库位于此目录，之前的需求书文件保留在上级目录的 `outputs` 中。
