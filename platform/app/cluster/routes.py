"""JSON API for cluster overview and ordinary application management."""

# JSON API 与管理界面共享同一组集群操作。
# 本层负责 HTTP 参数、权限冲突状态与 JSON 错误封装。
# 统一使用版本化前缀，让脚本可以调用稳定入口。
from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel, Field

from app.cluster.operations import AppSpec, ClusterOperations
from app.cluster.resources import API_ERRORS, ClusterError, api_error, connect

router = APIRouter(prefix="/api/v1", tags=["cluster"])


# 部署请求只包含业务镜像、资源名、端口和初始副本数。
# CPU 与内存的预置数值由集群操作层维护。
# AppSpec 执行跨字段及 Kubernetes 约束校验。
class CreateAppRequest(BaseModel):
    name: str
    image: str
    container_port: int
    replicas: int = 1


# 批量删除显式携带待删名称和确认选项。
# 缺少名称或确认时拒绝发起删除，避免把空列表误解为删除全部。
class BulkDeleteRequest(BaseModel):
    names: list[str] = Field(default_factory=list)
    confirm: bool = False


# 每个发起实际操作的 API 请求建立自己的 Kubernetes 客户端。
# ClusterError 直接保留业务状态码，集群 API 错误走统一错误转换。
# 操作回调接收业务对象，便于读取接口和写入接口复用这段连接逻辑。
def _run(action, operation):
    try:
        # JSON 状态和 HTML 页面一致源自 Kubernetes API 的实时数据。
        # 路由返回的普通字典可由 FastAPI 自动序列化。
        # 修改请求仍通过操作模块中的验证和所有权检查。
        with connect() as resources:
            return operation(ClusterOperations(resources))
    except ClusterError as error:
        # 错误 detail 保留应用原因，调用方可以据 HTTP 码判断重试方式。
        # 连接和读写异常走一致的 Kubernetes 错误转换。
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error
    except API_ERRORS as error:
        mapped = api_error(action, error)
        raise HTTPException(status_code=mapped.status_code, detail=str(mapped)) from error


# 概览、节点与 Pod 查询使用平台资源归属规则。
# 将较详细的节点、Pod 视图拆成独立端点，脚本可以按需读取。
@router.get("/cluster")
def cluster_overview():
    return _run("读取集群概览", lambda operations: operations.overview())


@router.get("/cluster/nodes")
def cluster_nodes():
    return _run("读取节点", lambda operations: operations.nodes())


# 可选 app 参数把 Pod 查询限定到某一个应用。
# 省略 app 参数时列出命名空间内平台管理的 Pod。
@router.get("/cluster/pods")
def cluster_pods(app: str | None = None):
    return _run("读取 Pod", lambda operations: operations.pods(app))


# 用 Deployment 列表表示应用列表。
# 详情路由另外展示关联 Service、Pod 和近期 Pod 事件。
@router.get("/apps")
def list_apps():
    return _run("读取应用", lambda operations: operations.apps())


@router.get("/apps/{name}")
def get_app(name: str):
    return _run("读取应用详情", lambda operations: operations.app(name))


# 返回 201 表示 API 请求创建了 Deployment 和 Service。
# 控制器准备 Pod 的过程可以继续通过详情接口观察。
@router.post("/apps", status_code=201)
def create_app(request: CreateAppRequest):
    # JSON Pydantic 数据完成类型解析，AppSpec 继续验证资源语义。
    # 返回结果中的名字用于调用详情或清理接口。
    return _run("部署应用", lambda operations: operations.create_app(AppSpec(**request.model_dump())))


# 按名称删除一个应用，实际资源的归属关系由业务层核对。
# 删除处理结果可能报告部分成功，脚本应检查 success 字段。
@router.delete("/apps/{name}")
def delete_app(name: str):
    return _run("删除应用", lambda operations: operations.delete_app(name))


# 批量删除使用 POST 允许调用方带确认数据。
# 业务层会逐项校验所有权并返回各自处理结果。
@router.post("/apps/bulk-delete")
def bulk_delete(request: BulkDeleteRequest):
    # 先检查前端确认与名称，再进入资源删除流程。
    # 真正操作前仍会重新验证资源归属。
    if not request.confirm or not request.names:
        raise HTTPException(status_code=422, detail="请确认并选择至少一个应用。")
    return _run("批量删除应用", lambda operations: operations.delete_apps(request.names))


# 全部清理有独立的确认语义。
# 候选名称来自平台应用列表，不接受外部资源列表或选择器。
@router.post("/apps/clear")
def clear_all(confirm: bool = Body(False, embed=True)):
    if not confirm:
        raise HTTPException(status_code=422, detail="请确认清理所有 KubeLab 应用。")
    return _run("清理所有应用", lambda operations: operations.delete_all_apps())
