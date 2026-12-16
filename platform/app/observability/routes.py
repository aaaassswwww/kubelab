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

# 该模块有一个HTML入口和一个 JSON 状态入口。
# 导航高亮由模板上下文决定，安装过程由 CLI 按需执行。
router = APIRouter(tags=["observability"])
templates = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")


# 允许通过环境变量覆盖访问地址，方便使用非默认端口转发。
# 这些访问地址面向本机浏览器。
# 修改本机端口时用环境变量显式对齐面板链接。
# ClusterIP 服务只作为 kubectl 转发的远端目标。
def _links() -> dict:
    return {
        "grafana_url": os.getenv("KUBELAB_GRAFANA_URL", "http://127.0.0.1:3000/"),
        "prometheus_url": os.getenv("KUBELAB_PROMETHEUS_URL", "http://127.0.0.1:9090/"),
    }


@router.get("/observability", response_class=HTMLResponse)
# 每次访问都查询当前上下文对应的组件状态。
# 监控命名空间缺失也可以渲染页面和安装说明。
# 读取失败保留 HTTP 错误码，便于诊断连接及权限问题。
def observability_page(request: Request):
    status = None
    error = None
    status_code = 200
    try:
        with connect() as resources:
            # 上下文管理器在本次查询结束后释放客户端连接。
            # 模板只接收状态数据，实际查询集中在控制器里。
            status = ObservabilityController(resources).status()
    except ClusterError as load_error:
        error, status_code = str(load_error), load_error.status_code
    except API_ERRORS as load_error:
        mapped = api_error("读取监控组件状态", load_error)
        error, status_code = str(mapped), mapped.status_code
    # 集群当前的就绪结果优先于历史启动诊断。手工恢复后，刷新即可看到正常状态。
    # 历史启动诊断与这次查询的集群错误可以同时出现。
    # 监控恢复后采用最新快照，历史提示自然消失。
    # 错误文本交给 Jinja 渲染，保持默认 HTML 转义。
    startup_error = None if status and status["ready"] else os.getenv("KUBELAB_OBSERVABILITY_STARTUP_ERROR")
    return templates.TemplateResponse(
        request=request, name="observability.html", status_code=status_code,
        context={"active": "observability", "error": error, "status": status,
                 "startup_error": startup_error, **_links()},
    )


@router.get("/api/v1/observability")
# 程序化调用返回组件级别和总体就绪状态。
# JSON API 沿用已有的错误转换，便于启动脚本读取结果。
# 监控数据面板的访问地址与 HTML 入口保持一致。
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
