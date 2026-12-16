# 自动化路由将 HTML 交互交给 HPA、商城和端口转发模块处理。
# 路由只组织请求参数、业务调用和呈现结果。
# 常规表单返回 HTML，压测控制与状态采用 JSON。
# Kubernetes 客户端错误在这里映射为可识别的 HTTP 状态和中文提示。
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.automation.access import PortForwarder
from app.automation.acceptance import snapshot
from app.automation.hpa import MAX_INT32, HpaConfig, HpaController
from app.automation.live import app_events
from app.automation.load import ProductLoad
from app.automation.store import StoreDeployer, StoreResult, store_components
from app.cluster.operations import NAME_PATTERN
from app.cluster.resources import API_ERRORS, ClusterError, api_error, connect


@asynccontextmanager
# 同一个应用生命周期共享 PortForwarder，实现进程复用。
# 退出应用时清理上次浏览器访问留下的转发进程。
# 路由依赖的客户端按请求建立，转发进程另有独立生命周期。
async def lifespan(app):
    forwarder = PortForwarder()
    app.state.kubelab_forwarder = forwarder
    try:
        yield
    finally:
        forwarder.close()


# 自动化页面使用独立模板目录，并回退到公共模板。
# 公共布局和共享 CPU 指标片段都从第二个目录解析。
# 遗留应用列表入口通过重定向保留，可复用当前管理页。
router = APIRouter(prefix="/automation", lifespan=lifespan)
BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=[BASE_DIR / "templates", BASE_DIR.parent / "templates"])


# 保持导航选中状态和错误样式一致。
# 出错页面保留业务状态码，以便实时刷新区别出异常响应。
# 附加 context 包含表单字段与可部分显示的结果。
def page(request: Request, template: str, error: ClusterError | None = None, **context):
    active = "store" if template in {"store.html", "store_acceptance.html"} else "apps"
    return templates.TemplateResponse(
        request=request, name=template, status_code=error.status_code if error else 200,
        context={"active": active, "error": str(error) if error else None, "max_int32": MAX_INT32, **context},
    )


@router.get("/apps", response_class=HTMLResponse)
def automation_apps(request: Request):
    return RedirectResponse(request.url_for("ui_apps"), status_code=303)


@router.get("/apps/{name}/events")
# 路径参数将成为 Kubernetes field selector 的一部分，先限制命名格式。
# 详情页版本可以订阅额外的 Service 和 Pod 事件。
# 事件流禁止代理缓存和缓冲，便于页面接收实际的更新时刻。
async def automation_app_events(name: str, detail: bool = False):
    if len(name) > 63 or not NAME_PATTERN.fullmatch(name):
        raise HTTPException(422, "无效的应用名称。")
    # 应用名来自可见请求路径，不接受整条 Kubernetes 选择器。
    # SSE 返回事件名称和提示，前端另发 GET 获取新快照。
    # 该路由为异步迭代，API Watch 不直接在路由函数里阻塞。
    return StreamingResponse(
        app_events(name, detail), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get("/apps/{name}/hpa", response_class=HTMLResponse)
# 页面同时读取应用、HPA 和指标服务连通性。
# 指标探测的告警与伸缩状态分开展示。
# 切换到无访问权限或资源不存在的应用时保留可读的错误页面。
# saved 来自保存后的跳转，告诉使用者表单修改已被 API 接受。
def automation_hpa(request: Request, name: str, saved: bool = False):
    try:
        with connect() as resources:
            # 每个路由结束后上下文管理器关闭 Kubernetes 客户端。
            # 浏览器可多次读取同一页面，状态来自集群当前结果。
            deployment = resources.deployment(name)
            controller = HpaController(resources)
            state = controller.status(deployment)
            # 单个请求内使用同一个客户端获取 Deployment 和状态。
            # 这一流程让错误响应与正常页面使用相同布局。
            # 没有 HPA 时页面仍提供启用入口和默认配置。
            warning = controller.metrics_warning()
    except ClusterError as error:
        return page(request, "hpa.html", error, name=name)
    except API_ERRORS as error:
        return page(request, "hpa.html", api_error("读取 HPA", error), name=name)
    return page(request, "hpa.html", name=name, deployment=deployment, hpa=state, fields=state.config,
                warning=warning, saved=saved)


@router.post("/apps/{name}/hpa", response_class=HTMLResponse)
# 保留表单里的原始字符串，可以在校验失败后回显用户输入。
# Python 整数转换完成后，再统一使用 HpaConfig 校验字段约束。
# 页面请求修改的是同一个应用的 HPA，Deployment 身份由控制器核对。
# 保存成功后重定向到 GET 页面，刷新浏览器不会再次提交表单。
def automation_save_hpa(
    request: Request, name: str, min_replicas: str = Form(""), max_replicas: str = Form(""),
    target_cpu: str = Form(""),
):
    fields = {"min_replicas": min_replicas, "max_replicas": max_replicas, "target_cpu": target_cpu}
    try:
        values = {key: int(value) for key, value in fields.items()}
    except ValueError:
        error = ClusterError("最小副本数、最大副本数和 CPU 目标使用率均须填写为整数。", 422)
        return page(request, "hpa.html", error, name=name, fields=fields)
    try:
        # 向集群提交前构造领域对象，确保前端与 API 使用统一参数约束。
        # 配置错误返回原始字段，便于用户只纠正指定项。
        # 保存成功重定向后，状态区可能暂时显示等待控制器同步。
        config = HpaConfig(**values)
        with connect() as resources:
            HpaController(resources).configure(resources.deployment(name), config)
    except ClusterError as error:
        return page(request, "hpa.html", error, name=name, fields=fields)
    except API_ERRORS as error:
        return page(request, "hpa.html", api_error("保存 HPA", error), name=name, fields=fields)
    url = request.url_for("automation_hpa", name=name).include_query_params(saved=1)
    return RedirectResponse(url, status_code=303)


@router.get("/apps/{name}/open", response_class=HTMLResponse)
# 仅在转发启动并监听以后，把浏览器重定向到本机 URL。
# 响应不能被缓存，因为转发地址需要随会话或对象变更。
# Service 是否内部访问、端口是否合规，由通用转发模块判断。
def automation_open_app(request: Request, name: str):
    try:
        with connect() as resources:
            url = request.app.state.kubelab_forwarder.open(resources, name)
    except ClusterError as error:
        return page(request, "open.html", error, name=name)
    except API_ERRORS as error:
        return page(request, "open.html", api_error("打开应用", error), name=name)
    return RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store"})


@router.get("/store", response_class=HTMLResponse)
def automation_store(request: Request):
    # 首次显示只计算配置项，GET 保持只读。
    # 用户按下一键部署或重试之后才执行写入。
    return page(request, "store.html", components=store_components())


# 页面先加载结构，再通过快照接口按需读取集群，连接故障时仍能打开。
@router.get("/store/acceptance", response_class=HTMLResponse)
def automation_store_acceptance(request: Request):
    return page(request, "store_acceptance.html")


# 快照 GET 保持只读，现有压测入口继续管理 Job 的启动和停止。
# 使用 no-store，浏览器刷新时读取正在变化的控制器状态。
@router.get("/store/acceptance/snapshot")
def store_acceptance_snapshot():
    try:
        with connect() as resources:
            result = snapshot(resources)
    except ClusterError as error:
        # 集群连接失败时保留错误码，前端可显示上次成功的快照。
        raise HTTPException(error.status_code, str(error)) from error
    except API_ERRORS as error:
        mapped = api_error("读取商城验收快照", error)
        raise HTTPException(mapped.status_code, str(mapped)) from error
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/store", response_class=HTMLResponse)
# 商城按钮与重试按钮使用同一个部署流程。
# 即使无法建立集群连接，页面也可以按三个组件展开错误。
# 部署逻辑负责逐项处理已有资源以及发生冲突的情况。
def automation_deploy_store(request: Request):
    components = store_components()
    try:
        with connect() as resources:
            # 连接本身失败时，为每个组件保留可见错误状态。
            # 结果对象可区分未执行和部分成功。
            # 页面重试按钮会按结果是否包含错误切换文字。
            results = StoreDeployer(resources).deploy(components)
    except ClusterError as error:
        results = [StoreResult(component, error=str(error)) for component in components]
        return page(request, "store.html", error, results=results)
    return page(request, "store.html", results=results)


# JSON action 只接受 start 和 stop。
# 启动可省略 UID，停止时用 UID 指定页面观察到的那一轮压测。
class LoadCommand(BaseModel):
    action: Literal["start", "stop"]
    uid: str = ""


@router.get("/store/product-load")
# 状态查询与应用详情的 HTML 刷新独立。
# 业务冲突和集群异常仍映射为 JSON 错误以匹配浏览器请求。
def product_load_status():
    try:
        with connect() as resources:
            # 浏览器 GET 可以同时读取终态任务日志中的汇总。
            # POST 动作继续返回轻量的任务状态，让每次轮询各自按需查询。
            return ProductLoad(resources).status(include_report=True)
    except ClusterError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except API_ERRORS as error:
        mapped = api_error("读取压力测试状态", error)
        raise HTTPException(mapped.status_code, str(mapped)) from error


@router.post("/store/product-load")
# 浏览器的变更操作限定在当前 KubeLab 来源。
# Origin 验证基于请求 URL，阻止从其他页面直接发起控制。
# Job 的并发启动和停止逻辑统一委托给 ProductLoad。
def product_load_command(request: Request, command: LoadCommand):
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "请从 KubeLab 页面操作压力测试。")
    try:
        # 切换动作的存储和并发控制全部由 Job 控制器负责。
        # HTTP 层在状态过期时转回可操作的错误信息。
        # 连接上下文保证请求结束后释放 Kubernetes 客户端。
        with connect() as resources:
            load = ProductLoad(resources)
            return load.start() if command.action == "start" else load.stop(command.uid)
    except ClusterError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except API_ERRORS as error:
        mapped = api_error("操作压力测试", error)
        raise HTTPException(mapped.status_code, str(mapped)) from error
