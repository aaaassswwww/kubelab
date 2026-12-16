"""HTML page and JSON API for the observability stack status."""

# 页面只读监控组件状态，资源部署由 scripts/start-observability.py 完成。
# 本机访问地址默认指向端口转发后的 Grafana 和 Prometheus 服务。
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.cluster.resources import API_ERRORS, ClusterError, api_error, connect
from app.observability.status import ObservabilityController

router = APIRouter(tags=["observability"])
templates = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")


# 允许通过环境变量覆盖访问地址，方便使用非默认端口转发。
def _links() -> dict:
    return {
        "grafana_url": os.getenv("KUBELAB_GRAFANA_URL", "http://127.0.0.1:3000/"),
        "prometheus_url": os.getenv("KUBELAB_PROMETHEUS_URL", "http://127.0.0.1:9090/"),
    }


@router.get("/observability", response_class=HTMLResponse)
def observability_page(request: Request):
    status = None
    error = None
    status_code = 200
    try:
        with connect() as resources:
            status = ObservabilityController(resources).status()
    except ClusterError as load_error:
        error, status_code = str(load_error), load_error.status_code
    except API_ERRORS as load_error:
        mapped = api_error("读取监控组件状态", load_error)
        error, status_code = str(mapped), mapped.status_code
    return templates.TemplateResponse(
        request=request, name="observability.html", status_code=status_code,
        context={"active": "observability", "error": error, "status": status, **_links()},
    )


@router.get("/api/v1/observability")
def observability_json():
    try:
        with connect() as resources:
            status = ObservabilityController(resources).status()
    except ClusterError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error
    except API_ERRORS as error:
        mapped = api_error("读取监控组件状态", error)
        raise HTTPException(status_code=mapped.status_code, detail=str(mapped)) from error
    return {**status, **_links()}
