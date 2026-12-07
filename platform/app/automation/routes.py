from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.automation.access import PortForwarder
from app.automation.hpa import MAX_INT32, HpaConfig, HpaController
from app.automation.live import app_events
from app.automation.load import ProductLoad
from app.automation.store import StoreDeployer, StoreResult, store_components
from app.cluster.operations import NAME_PATTERN
from app.cluster.resources import API_ERRORS, ClusterError, api_error, connect


@asynccontextmanager
async def lifespan(app):
    forwarder = PortForwarder()
    app.state.kubelab_forwarder = forwarder
    try:
        yield
    finally:
        forwarder.close()


router = APIRouter(prefix="/automation", lifespan=lifespan)
BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=[BASE_DIR / "templates", BASE_DIR.parent / "templates"])


def page(request: Request, template: str, error: ClusterError | None = None, **context):
    active = "store" if template == "store.html" else "apps"
    return templates.TemplateResponse(
        request=request, name=template, status_code=error.status_code if error else 200,
        context={"active": active, "error": str(error) if error else None, "max_int32": MAX_INT32, **context},
    )


@router.get("/apps", response_class=HTMLResponse)
def automation_apps(request: Request):
    return RedirectResponse(request.url_for("ui_apps"), status_code=303)


@router.get("/apps/{name}/events")
async def automation_app_events(name: str, detail: bool = False):
    if len(name) > 63 or not NAME_PATTERN.fullmatch(name):
        raise HTTPException(422, "无效的应用名称。")
    return StreamingResponse(
        app_events(name, detail), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get("/apps/{name}/hpa", response_class=HTMLResponse)
def automation_hpa(request: Request, name: str, saved: bool = False):
    try:
        with connect() as resources:
            deployment = resources.deployment(name)
            controller = HpaController(resources)
            state = controller.status(deployment)
            warning = controller.metrics_warning()
    except ClusterError as error:
        return page(request, "hpa.html", error, name=name)
    except API_ERRORS as error:
        return page(request, "hpa.html", api_error("读取 HPA", error), name=name)
    return page(request, "hpa.html", name=name, deployment=deployment, hpa=state, fields=state.config,
                warning=warning, saved=saved)


@router.post("/apps/{name}/hpa", response_class=HTMLResponse)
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
    return page(request, "store.html", components=store_components())


@router.post("/store", response_class=HTMLResponse)
def automation_deploy_store(request: Request):
    components = store_components()
    try:
        with connect() as resources:
            results = StoreDeployer(resources).deploy(components)
    except ClusterError as error:
        results = [StoreResult(component, error=str(error)) for component in components]
        return page(request, "store.html", error, results=results)
    return page(request, "store.html", results=results)


class LoadCommand(BaseModel):
    action: Literal["start", "stop"]
    uid: str = ""


@router.get("/store/product-load")
def product_load_status():
    try:
        with connect() as resources:
            return ProductLoad(resources).status()
    except ClusterError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except API_ERRORS as error:
        mapped = api_error("读取压力测试状态", error)
        raise HTTPException(mapped.status_code, str(mapped)) from error


@router.post("/store/product-load")
def product_load_command(request: Request, command: LoadCommand):
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "请从 KubeLab 页面操作压力测试。")
    try:
        with connect() as resources:
            load = ProductLoad(resources)
            return load.start() if command.action == "start" else load.stop(command.uid)
    except ClusterError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except API_ERRORS as error:
        mapped = api_error("操作压力测试", error)
        raise HTTPException(mapped.status_code, str(mapped)) from error
