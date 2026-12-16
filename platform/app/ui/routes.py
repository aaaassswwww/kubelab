# 本模块提供服务器端渲染的集群概览、应用列表和生命周期表单。
# HTML 和 JSON 路由使用同一集群操作模块。
# 页面将业务错误渲染为可读状态，供现场排障。
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.automation.hpa import HpaController
from app.cluster.operations import AppSpec, ClusterOperations
from app.cluster.resources import API_ERRORS, LOCAL_ACCESS, ClusterError, api_error, connect
from app.cluster.rollout import RolloutController, RolloutPolicy
from app.cluster.scaling import ScaleController


# HTML 路由的默认响应类型使表单错误仍保留正常页面结构。
# 模板路径从当前模块定位，可以在不同工作目录启动服务器。
router = APIRouter(default_response_class=HTMLResponse)
templates = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")


# 公共渲染入口保留导航高亮以及请求对象。
# 业务错误状态码随 HTML 一起返回，前端可以识别失败。
# 额外上下文传给模板，比如表单原始文本和操作结果。
def page(request: Request, template: str, active: str, error: ClusterError | None = None, **context):
    return templates.TemplateResponse(
        request=request,
        name=template,
        status_code=error.status_code if error else 200,
        context={"active": active, "error": str(error) if error else None, **context},
    )


@router.get("/")
# 首先读取节点，用来确认配置的 Kubernetes 集群可达。
# 节点信息复用于概览计算，减少重复读取。
def home(request: Request):
    try:
        with connect() as resources:
            operations = ClusterOperations(resources)
            nodes = operations.nodes()
            overview = operations.overview(nodes)
    except ClusterError as error:
        return page(request, "index.html", "overview", error)
    # 后端把 Kubernetes API 错误转换成用户可识别的失败原因。
    # 节点请求成功才计算就绪节点和 Pod 数。
    except API_ERRORS as error:
        return page(request, "index.html", "overview", api_error("读取集群概览", error))
    return page(request, "index.html", "overview", overview=overview, nodes=nodes)


@router.get("/apps")
# 列表每次请求重新读取集群，体现其他页面创建或删除应用后的结果。
# 当命名空间尚未建立时，页面可以正常展示空列表。
def ui_apps(request: Request):
    try:
        # 连接作用域覆盖单次应用列表查询。
        # 模板获得的是已转换的展示字段，而非 Kubernetes 客户端。
        with connect() as resources:
            applications = ClusterOperations(resources).apps()
    except ClusterError as error:
        return page(request, "apps.html", "apps", error)
    except API_ERRORS as error:
        return page(request, "apps.html", "apps", api_error("读取应用列表", error))
    return page(request, "apps.html", "apps", applications=applications)


@router.get("/deploy")
# GET 只准备表单初始值，部署写入交给下一次表单提交。
# 镜像地址和端口由使用者根据待部署服务填写。
def ui_new_app(request: Request):
    return page(request, "deploy.html", "deploy", fields={"replicas": 1})


@router.post("/deploy")
# 保留用户输入的原始类型与文本供失败后回填。
# 先完成整数字段转换，再统一通过 AppSpec 验证。
# 成功后跳转到详情，刷新只会重新读取状态。
def ui_deploy(request: Request, name: str = Form(""), image: str = Form(""),
              container_port: str = Form(""), replicas: str = Form("")):
    fields = {"name": name, "image": image, "container_port": container_port, "replicas": replicas}
    try:
        port, count = int(container_port), int(replicas)
    except ValueError:
        error = ClusterError("容器端口和初始副本数均须填写为整数。", 422)
        # 表单保留原始字段后即可带错误重新渲染。
        # 这样填错端口时无需重新输入镜像和应用名。
        return page(request, "deploy.html", "deploy", error, fields=fields)
    try:
        spec = AppSpec(name, image, port, count)
        # 业务参数验证通过后才获取 Kubernetes 客户端。
        # API 接受部署请求后，控制器再异步准备工作负载。
        with connect() as resources:
            ClusterOperations(resources).create_app(spec)
    except ClusterError as error:
        return page(request, "deploy.html", "deploy", error, fields=fields)
    except API_ERRORS as error:
        return page(request, "deploy.html", "deploy", api_error("部署应用", error), fields=fields)
    # 详情页通过查询参数显示刚接受部署请求的提示。
    # 303 重定向将后续刷新转为 GET，避免重复提交写操作。
    url = request.url_for("ui_app_detail", name=name).include_query_params(created=1)
    return RedirectResponse(url, status_code=303)


# 详情上下文把可单独失败的 HPA 和滚动状态分开读取。
# 任一附加模块读取失败只影响对应面板。
# 应用主状态仍可供用户判断 Deployment、Service 和 Pod。
# 页面上的多个功能共用同一请求内的 Kubernetes 客户端。
# 不同控制器的独立失败反馈使详情仍能展示其它资源。
# 应用详情渲染前要组装表单默认值和各控制器状态。
def _detail_context(resources, name: str) -> dict:
    deployment = resources.deployment(name)
    application = ClusterOperations(resources).app(name)
    hpa = hpa_error = None
    try:
        hpa = HpaController(resources).status(deployment)
    except ClusterError as error:
        hpa_error = str(error)
    except API_ERRORS as error:
        hpa_error = str(api_error("读取 HPA", error))
    # 手动伸缩会检查现有 HPA，面板可能表示正在使用自动伸缩。
    # HPA 和手动伸缩各有提示，管理员可以看到提交受限的实际原因。
    scale = scale_error = None
    try:
        scale = ScaleController(resources).status(deployment)
    except ClusterError as error:
        scale_error = str(error)
    except API_ERRORS as error:
        scale_error = str(api_error("读取副本伸缩状态", error))
    rollout = rollout_error = None
    # 策略读取为独立操作，已有发布状态仍可随事件更新。
    # 加载成功的策略值会为表单提供当前值。
    policy = policy_error = None
    controller = RolloutController(resources)
    try:
        rollout = controller.status(deployment)
    except ClusterError as error:
        rollout_error = str(error)
    except API_ERRORS as error:
        rollout_error = str(api_error("读取滚动更新状态", error))
    try:
        policy = controller.policy(deployment)
    except ClusterError as error:
        policy_error = str(error)
    except API_ERRORS as error:
        policy_error = str(api_error("读取发布策略", error))
    # 页面先根据访问注解判断是否有资格显示入口。
    # 相同入口还受到 Pod 就绪状态与转发服务检查约束。
    service = application["service"]
    can_open = bool(service and (service["access"] is None or service["access"] == LOCAL_ACCESS))
    return {
        "application": application, "can_open": can_open, "hpa": hpa, "hpa_error": hpa_error,
        "scale": scale, "scale_error": scale_error,
        "rollout": rollout, "rollout_error": rollout_error,
        "policy": policy, "policy_error": policy_error,
    }


# 正常详情页与滚动操作失败回显共用同一套读取和渲染流程。
# 业务错误保留状态码，并保留用户刚提交的镜像文本便于修改。
# 重新读取集群失败时仍渲染错误页，不让错误处理本身再次抛出异常。
# 表单动作失败时保留最初的业务错误，同时尽量取得最新状态。
# 正常详情与失败后的详情采用同一套访问权限和页面入口判断。
# 保留用户提交的参数可以减少因网络冲突而重复填写。
def _render_detail(request: Request, name: str, *, error: ClusterError | None = None,
                   image_field: str | None = None, replicas_field: str | None = None,
                   policy_fields: dict[str, str] | None = None, notice: str | None = None):
    context = {}
    try:
        with connect() as resources:
            context = _detail_context(resources, name)
    except ClusterError as load_error:
        error = error or load_error
    except API_ERRORS as load_error:
        error = error or api_error("读取应用详情", load_error)
    # 打开详情时默认填入工作负载当前镜像。
    # 用户提交失败后的输入优先显示，便于在原值上继续修改。
    if image_field is None and context.get("application"):
        image_field = context["application"].get("image") or ""
    if replicas_field is None and context.get("scale"):
        replicas_field = str(context["scale"].desired_replicas)
    # 发布策略页面以文本表单呈现整数或百分比。
    # 统一的策略对象负责在提交时归一化为 Kubernetes 可接受的值。
    if policy_fields is None and context.get("policy"):
        policy = context["policy"]
        policy_fields = {
            "max_surge": str(policy.max_surge),
            "max_unavailable": str(policy.max_unavailable),
            "min_ready_seconds": str(policy.min_ready_seconds),
            "progress_deadline_seconds": str(policy.progress_deadline_seconds),
        }
    return page(request, "detail.html", "apps", error, name=name, image_field=image_field,
                replicas_field=replicas_field, policy_fields=policy_fields, notice=notice, **context)


@router.get("/apps/{name}")
# 详情主要展示应用与 Pod，HPA 和滚动状态查询允许单独失败。
# 重定向后的查询参数转换成页面提示，刷新页面不会重复提交写操作。
def ui_app_detail(request: Request, name: str, created: str = "", updated: str = "",
                  restarted: str = "", rolled_back: str = "", scaled: str = "",
                  policy_saved: str = ""):
    # 通知由已完成的表单提交跳转产生。
    # 详情页下一次读取的集群状态可能仍在等待控制器同步。
    notice = None
    if created == "1":
        notice = "Deployment 和 Service 已创建。可刷新此页查看 Pod 是否就绪。"
    elif updated == "1":
        notice = "镜像已更新，Kubernetes 正在滚动更新 Pod。可刷新或等待状态更新。"
    elif restarted == "1":
        notice = "已触发滚动重启，Kubernetes 正在逐步替换 Pod。"
    elif rolled_back.isdigit():
        notice = f"已发起回滚到修订版本 {rolled_back}，Kubernetes 正在滚动更新 Pod。"
    elif scaled.isdigit():
        notice = f"已提交副本数调整为 {scaled}，Kubernetes 正在调整 Pod。"
    elif policy_saved == "1":
        notice = "发布策略已保存，新的参数将用于后续滚动更新。"
    return _render_detail(request, name, notice=notice)


@router.post("/apps/{name}/image")
# 滚动更新只提交主容器镜像，校验失败时保留输入内容回到详情表单。
# 成功后 303 重定向，刷新浏览器不会重复提交补丁。
# Deployment 和镜像身份都要由应用层校验。
# 页面先回报提交结果，发布完成由随后的详情状态确认。
def ui_update_image(request: Request, name: str, image: str = Form("")):
    try:
        with connect() as resources:
            RolloutController(resources).update_image(resources.deployment(name), image)
    except ClusterError as error:
        return _render_detail(request, name, error=error, image_field=image)
    except API_ERRORS as error:
        return _render_detail(request, name, error=api_error("更新镜像", error), image_field=image)
    url = request.url_for("ui_app_detail", name=name).include_query_params(updated=1)
    return RedirectResponse(url, status_code=303)


@router.post("/apps/{name}/restart")
# 滚动重启不改变镜像与副本配置，仅通过 Pod 模板注解触发替换。
def ui_restart_app(request: Request, name: str):
    try:
        with connect() as resources:
            RolloutController(resources).restart(resources.deployment(name))
    except ClusterError as error:
        return _render_detail(request, name, error=error)
    except API_ERRORS as error:
        return _render_detail(request, name, error=api_error("滚动重启", error))
    url = request.url_for("ui_app_detail", name=name).include_query_params(restarted=1)
    return RedirectResponse(url, status_code=303)


@router.post("/apps/{name}/rollback")
# 修订版本来自隐藏表单字段，先解析整数再交给控制器核对归属与当前版本。
def ui_rollback_app(request: Request, name: str, revision: str = Form("")):
    try:
        number = int(revision)
    except ValueError:
        error = ClusterError("修订版本须为整数。", 422)
        return _render_detail(request, name, error=error)
    try:
        with connect() as resources:
            RolloutController(resources).rollback(resources.deployment(name), number)
    except ClusterError as error:
        return _render_detail(request, name, error=error)
    except API_ERRORS as error:
        return _render_detail(request, name, error=api_error("回滚应用", error))
    url = request.url_for("ui_app_detail", name=name).include_query_params(rolled_back=number)
    return RedirectResponse(url, status_code=303)


@router.post("/apps/{name}/scale")
# 副本数来自表单文本，先解析为整数再交给控制器校验范围与 HPA 冲突。
# 失败时保留用户输入，成功跳转后刷新页面读取新的 Deployment 状态。
def ui_scale_app(request: Request, name: str, replicas: str = Form("")):
    try:
        count = int(replicas)
    except ValueError:
        error = ClusterError("副本数须为正整数。", 422)
        return _render_detail(request, name, error=error, replicas_field=replicas)
    try:
        with connect() as resources:
            ScaleController(resources).scale(resources.deployment(name), count)
    except ClusterError as error:
        return _render_detail(request, name, error=error, replicas_field=replicas)
    except API_ERRORS as error:
        return _render_detail(request, name, error=api_error("调整副本数", error), replicas_field=replicas)
    url = request.url_for("ui_app_detail", name=name).include_query_params(scaled=count)
    return RedirectResponse(url, status_code=303)


@router.post("/apps/{name}/strategy")
# 秒数字段先解析为整数，其余字段保留原始文本供 RolloutPolicy 统一校验。
# 校验失败回显已填写内容，成功后重定向并显示保存提示。
def ui_update_strategy(request: Request, name: str, max_surge: str = Form(""),
                       max_unavailable: str = Form(""), min_ready_seconds: str = Form(""),
                       progress_deadline_seconds: str = Form("")):
    fields = {
        "max_surge": max_surge, "max_unavailable": max_unavailable,
        "min_ready_seconds": min_ready_seconds,
        "progress_deadline_seconds": progress_deadline_seconds,
    }
    try:
        min_ready, deadline = int(min_ready_seconds), int(progress_deadline_seconds)
    except ValueError:
        error = ClusterError("minReadySeconds 和 progressDeadlineSeconds 须填写为整数。", 422)
        return _render_detail(request, name, error=error, policy_fields=fields)
    try:
        policy = RolloutPolicy(max_surge, max_unavailable, min_ready, deadline)
        with connect() as resources:
            RolloutController(resources).configure_policy(resources.deployment(name), policy)
    except ClusterError as error:
        return _render_detail(request, name, error=error, policy_fields=fields)
    except API_ERRORS as error:
        return _render_detail(request, name, error=api_error("保存发布策略", error), policy_fields=fields)
    url = request.url_for("ui_app_detail", name=name).include_query_params(policy_saved=1)
    return RedirectResponse(url, status_code=303)


# 删除流程分为预览和实际执行。
# 预览负责生成候选应用列表并保持集群只读。
# 候选可以来自一行、选择多行或当前管理列表。
@router.post("/apps/delete/review")
def ui_review_delete(request: Request, names: Annotated[list[str] | None, Form()] = None,
                     single: str = Form(""), scope: str = Form("selected")):
    # 全部清理候选来自当前应用列表，包含已归属平台的商城实例。
    # 选择模式下使用表单提供的应用名，顺序与界面选择一致。
    try:
        if scope == "all":
            with connect() as resources:
                names = [item["name"] for item in ClusterOperations(resources).apps()]
        elif single:
            names = [single]
        # 列表去重后再判断是否有可操作对象。
        # 确认页携带此处生成的名称，供使用者审核。
        names = list(dict.fromkeys(names or []))
        if not names:
            raise ClusterError("没有可清理的应用。" if scope == "all" else "请至少选择一个应用。", 422)
    except ClusterError as error:
        return page(request, "delete.html", "apps", error)
    except API_ERRORS as error:
        return page(request, "delete.html", "apps", api_error("读取待清理应用", error))
    return page(request, "delete.html", "apps", names=names)


@router.post("/apps/delete/execute")
# 执行阶段需要明确确认和非空名称集合。
# 由集群模块逐项重新读取和验证对象，预览只是快照。
# 若后端连接失败，原候选列表仍可用于诊断和再次确认。
def ui_delete(request: Request, names: Annotated[list[str] | None, Form()] = None,
              confirmed: str = Form("")):
    names = list(dict.fromkeys(names or []))
    # 执行请求独立校验确认数据。
    # 空名单和未确认名单都在发起删除前报告。
    if confirmed != "yes" or not names:
        return page(request, "delete.html", "apps", ClusterError("请先选择并确认要删除的应用。", 422))
    try:
        # 执行阶段按名称逐个处理，以便由后端验证当前资源身份。
        # 批次结束后显示全部处理结果，帮助用户判断哪些需要重试。
        with connect() as resources:
            results = ClusterOperations(resources).delete_apps(names)
    except ClusterError as error:
        return page(request, "delete.html", "apps", error, names=names)
    except API_ERRORS as error:
        return page(request, "delete.html", "apps", api_error("删除应用", error), names=names)
    return page(request, "delete.html", "apps", results=results)
