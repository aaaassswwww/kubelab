from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.automation.hpa import HpaController
from app.cluster.operations import AppSpec, ClusterOperations
from app.cluster.resources import API_ERRORS, LOCAL_ACCESS, ClusterError, api_error, connect


router = APIRouter(default_response_class=HTMLResponse)
templates = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")


def page(request: Request, template: str, active: str, error: ClusterError | None = None, **context):
    return templates.TemplateResponse(
        request=request,
        name=template,
        status_code=error.status_code if error else 200,
        context={"active": active, "error": str(error) if error else None, **context},
    )


@router.get("/")
def home(request: Request):
    try:
        with connect() as resources:
            operations = ClusterOperations(resources)
            nodes = operations.nodes()
            overview = operations.overview(nodes)
    except ClusterError as error:
        return page(request, "index.html", "overview", error)
    except API_ERRORS as error:
        return page(request, "index.html", "overview", api_error("读取集群概览", error))
    return page(request, "index.html", "overview", overview=overview, nodes=nodes)


@router.get("/apps")
def ui_apps(request: Request):
    try:
        with connect() as resources:
            applications = ClusterOperations(resources).apps()
    except ClusterError as error:
        return page(request, "apps.html", "apps", error)
    except API_ERRORS as error:
        return page(request, "apps.html", "apps", api_error("读取应用列表", error))
    return page(request, "apps.html", "apps", applications=applications)


@router.get("/deploy")
def ui_new_app(request: Request):
    return page(request, "deploy.html", "deploy", fields={"replicas": 1})


@router.post("/deploy")
def ui_deploy(request: Request, name: str = Form(""), image: str = Form(""),
              container_port: str = Form(""), replicas: str = Form("")):
    fields = {"name": name, "image": image, "container_port": container_port, "replicas": replicas}
    try:
        port, count = int(container_port), int(replicas)
    except ValueError:
        error = ClusterError("容器端口和初始副本数均须填写为整数。", 422)
        return page(request, "deploy.html", "deploy", error, fields=fields)
    try:
        spec = AppSpec(name, image, port, count)
        with connect() as resources:
            ClusterOperations(resources).create_app(spec)
    except ClusterError as error:
        return page(request, "deploy.html", "deploy", error, fields=fields)
    except API_ERRORS as error:
        return page(request, "deploy.html", "deploy", api_error("部署应用", error), fields=fields)
    url = request.url_for("ui_app_detail", name=name).include_query_params(created=1)
    return RedirectResponse(url, status_code=303)


@router.get("/apps/{name}")
def ui_app_detail(request: Request, name: str, created: str = ""):
    hpa = hpa_error = None
    try:
        with connect() as resources:
            application = ClusterOperations(resources).app(name)
            try:
                hpa = HpaController(resources).status(resources.deployment(name))
            except ClusterError as error:
                hpa_error = str(error)
            except API_ERRORS as error:
                hpa_error = str(api_error("读取 HPA", error))
    except ClusterError as error:
        return page(request, "detail.html", "apps", error, name=name)
    except API_ERRORS as error:
        return page(request, "detail.html", "apps", api_error("读取应用详情", error), name=name)
    service = application["service"]
    can_open = bool(service and (service["access"] is None or service["access"] == LOCAL_ACCESS))
    return page(request, "detail.html", "apps", name=name, application=application, can_open=can_open,
                created=created == "1", hpa=hpa, hpa_error=hpa_error)


@router.post("/apps/delete/review")
def ui_review_delete(request: Request, names: Annotated[list[str] | None, Form()] = None,
                     single: str = Form(""), scope: str = Form("selected")):
    try:
        if scope == "all":
            with connect() as resources:
                names = [item["name"] for item in ClusterOperations(resources).apps()]
        elif single:
            names = [single]
        names = list(dict.fromkeys(names or []))
        if not names:
            raise ClusterError("没有可清理的应用。" if scope == "all" else "请至少选择一个应用。", 422)
    except ClusterError as error:
        return page(request, "delete.html", "apps", error)
    except API_ERRORS as error:
        return page(request, "delete.html", "apps", api_error("读取待清理应用", error))
    return page(request, "delete.html", "apps", names=names)


@router.post("/apps/delete/execute")
def ui_delete(request: Request, names: Annotated[list[str] | None, Form()] = None,
              confirmed: str = Form("")):
    names = list(dict.fromkeys(names or []))
    if confirmed != "yes" or not names:
        return page(request, "delete.html", "apps", ClusterError("请先选择并确认要删除的应用。", 422))
    try:
        with connect() as resources:
            results = ClusterOperations(resources).delete_apps(names)
    except ClusterError as error:
        return page(request, "delete.html", "apps", error, names=names)
    except API_ERRORS as error:
        return page(request, "delete.html", "apps", api_error("删除应用", error), names=names)
    return page(request, "delete.html", "apps", results=results)
