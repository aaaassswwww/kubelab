from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.automation.routes import router as automation_router
from app.cluster.routes import router as cluster_router
from app.observability.routes import router as observability_router
from app.ui.routes import router as ui_router

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="KubeLab")
app.mount("/static", StaticFiles(directory=BASE_DIR / "ui" / "static"), name="static")
app.include_router(ui_router)
app.include_router(automation_router)
app.include_router(cluster_router)
app.include_router(observability_router)


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "kubelab-platform"}
