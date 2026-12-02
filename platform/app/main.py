from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.automation.routes import router as automation_router
from app.cluster.routes import router as cluster_router

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

app = FastAPI(title="KubeLab")
app.include_router(automation_router)
app.include_router(cluster_router)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"project_name": "KubeLab"},
    )


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "kubelab-platform"}
