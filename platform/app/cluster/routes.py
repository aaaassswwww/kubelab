"""JSON API for cluster overview and ordinary application management."""

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel, Field

from app.cluster.operations import AppSpec, ClusterOperations
from app.cluster.resources import API_ERRORS, ClusterError, api_error, connect

router = APIRouter(prefix="/api/v1", tags=["cluster"])


class CreateAppRequest(BaseModel):
    name: str
    image: str
    container_port: int
    replicas: int = 1


class BulkDeleteRequest(BaseModel):
    names: list[str] = Field(default_factory=list)
    confirm: bool = False


def _run(action, operation):
    try:
        with connect() as resources:
            return operation(ClusterOperations(resources))
    except ClusterError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error
    except API_ERRORS as error:
        mapped = api_error(action, error)
        raise HTTPException(status_code=mapped.status_code, detail=str(mapped)) from error


@router.get("/cluster")
def cluster_overview():
    return _run("读取集群概览", lambda operations: operations.overview())


@router.get("/cluster/nodes")
def cluster_nodes():
    return _run("读取节点", lambda operations: operations.nodes())


@router.get("/cluster/pods")
def cluster_pods(app: str | None = None):
    return _run("读取 Pod", lambda operations: operations.pods(app))


@router.get("/apps")
def list_apps():
    return _run("读取应用", lambda operations: operations.apps())


@router.get("/apps/{name}")
def get_app(name: str):
    return _run("读取应用详情", lambda operations: operations.app(name))


@router.post("/apps", status_code=201)
def create_app(request: CreateAppRequest):
    return _run("部署应用", lambda operations: operations.create_app(AppSpec(**request.model_dump())))


@router.delete("/apps/{name}")
def delete_app(name: str):
    return _run("删除应用", lambda operations: operations.delete_app(name))


@router.post("/apps/bulk-delete")
def bulk_delete(request: BulkDeleteRequest):
    if not request.confirm or not request.names:
        raise HTTPException(status_code=422, detail="请确认并选择至少一个应用。")
    return _run("批量删除应用", lambda operations: operations.delete_apps(request.names))


@router.post("/apps/clear")
def clear_all(confirm: bool = Body(False, embed=True)):
    if not confirm:
        raise HTTPException(status_code=422, detail="请确认清理所有 KubeLab 应用。")
    return _run("清理所有应用", lambda operations: operations.delete_all_apps())
