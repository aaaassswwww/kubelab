from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.automation.routes import router as automation_router
from app.cluster.routes import router as cluster_router
from app.observability.routes import router as observability_router
from app.ui.routes import router as ui_router

# 静态资源位置相对于安装后的 Python 模块。
# 管理界面、集群接口、自动化和监控各自注册自己的路由。
BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="KubeLab")
app.mount("/static", StaticFiles(directory=BASE_DIR / "ui" / "static"), name="static")
app.include_router(ui_router)
app.include_router(automation_router)
app.include_router(cluster_router)
app.include_router(observability_router)


@app.get("/healthz")
# 这个接口用于判断平台 HTTP 进程是否已成功启动。
# 各集群依赖的健康状态由对应业务页面或 API 查询。
def healthz():
    return {"status": "ok", "service": "kubelab-platform"}
