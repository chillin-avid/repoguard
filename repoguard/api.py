"""FastAPI HTTP 边界和本地前端托管。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .coding import CodingService
from .config import settings
from .coordinator import ReviewCoordinator
from .demo import create_demo_repository, current_demo_repository
from .models import (
    ApprovalRequest,
    CodingFollowupRequest,
    CodingSession,
    CodingTaskRequest,
    ReviewFollowupRequest,
    ReviewRequest,
    ReviewRun,
)
from .pipeline import ReviewService
from .report import write_report
from .runtimes import runtime_capabilities

app = FastAPI(
    title="RepoGuard Review and Coding Agent",
    version="0.1.0",
    description=("Read-only review plus persistent, isolated, and verified coding sessions."),
)


service = ReviewService()
coordinator = ReviewCoordinator(service)
coding_service = CodingService()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    """把根地址跳转到本地可视化控制台。"""

    return RedirectResponse(url="/app/")


@app.get("/health")
def health() -> dict:
    """轻量健康检查，不触发模型、Git 或外部网络。"""

    return {"status": "healthy", "service": "repoguard", "version": "0.1.0"}


@app.get("/api/runtimes")
def runtimes() -> dict:
    """返回 Runtime 安装与配置能力，供前端生成下拉选项。"""

    return {"runtimes": runtime_capabilities()}


@app.get("/api/config")
def client_config() -> dict:
    """返回非敏感客户端配置；绝不下发 API Key。"""

    demo = current_demo_repository()
    return {
        "demo_repository": str(demo) if demo else None,
        "project_name": "RepoGuard",
        "version": "0.1.0",
        "coding_agent": coding_service.capability(),
    }


@app.post("/api/demo/prepare")
def prepare_demo() -> dict:
    """重建安全受控的示例 Git 仓库。"""

    try:
        repository = create_demo_repository()
        return {"repository": str(repository)}
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/reviews", response_model=ReviewRun)
def create_review(request: ReviewRequest) -> ReviewRun:
    """创建只审查或一键审查修复任务，并返回完整结构化 ReviewRun。"""

    try:
        return coordinator.start(request)
    except (KeyError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/reviews", response_model=list[ReviewRun])
def list_reviews() -> list[ReviewRun]:
    """列出最近审查任务。"""

    return service.list()


@app.get("/api/reviews/{run_id}", response_model=ReviewRun)
def get_review(run_id: str) -> ReviewRun:
    """读取单个审查任务，不存在时返回 404。"""

    try:
        return service.get(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Review run not found") from exc


@app.post("/api/reviews/{run_id}/messages", response_model=ReviewRun)
def continue_review_conversation(
    run_id: str,
    request: ReviewFollowupRequest,
) -> ReviewRun:
    """让中心 Agent 基于原始 Finding、Diff 和验证结果回答后续问题。"""

    try:
        return coordinator.answer(run_id, request)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/reviews/{run_id}/report")
def download_report(run_id: str) -> FileResponse:
    """重新生成并下载 Markdown 报告，同时验证路径位于 RunStore 内。"""

    try:
        run = service.get(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Review run not found") from exc
    path = write_report(run, service.store.root).resolve()
    try:
        path.relative_to(service.store.root)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Report path is outside run storage") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Report file not found")
    return FileResponse(
        path,
        media_type="text/markdown; charset=utf-8",
        filename=f"repoguard-{run_id}.md",
    )


@app.post("/api/coding/sessions", response_model=CodingSession)
def create_coding_session(request: CodingTaskRequest) -> CodingSession:
    """创建持续编程会话并同步完成第一个 Agent 修改回合。"""

    try:
        return coding_service.create(request)
    except (KeyError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/coding/sessions", response_model=list[CodingSession])
def list_coding_sessions() -> list[CodingSession]:
    """列出最近的持续编程会话。"""

    return coding_service.list()


@app.get("/api/coding/sessions/{session_id}", response_model=CodingSession)
def get_coding_session(session_id: str) -> CodingSession:
    """读取一个编程会话的消息、Diff 和验证结果。"""

    try:
        return coding_service.get(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="编程会话不存在") from exc


@app.post("/api/coding/sessions/{session_id}/messages", response_model=CodingSession)
def continue_coding_session(
    session_id: str,
    request: CodingFollowupRequest,
) -> CodingSession:
    """把用户补充要求交给同一 Worktree 中的 Agent 继续返工。"""

    try:
        return coding_service.follow_up(session_id, request)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="编程会话不存在") from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/coding/sessions/{session_id}/apply", response_model=CodingSession)
def apply_coding_session(session_id: str) -> CodingSession:
    """最终验证后把累计编程 Diff 写回原仓库。"""

    try:
        return coding_service.apply(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="编程会话不存在") from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/coding/sessions/{session_id}/undo", response_model=CodingSession)
def undo_coding_session(session_id: str) -> CodingSession:
    """在目标文件未被继续修改时撤销编程会话写回。"""

    try:
        return coding_service.undo(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="编程会话不存在") from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/reviews/{run_id}/approve", response_model=ReviewRun)
def approve_review(run_id: str, request: ApprovalRequest) -> ReviewRun:
    """接收一次显式审批，完成隔离修复、验证和原仓库写回；冲突使用 409 表达。"""

    try:
        return coordinator.repair_selected(run_id, request)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/reviews/{run_id}/undo", response_model=ReviewRun)
def undo_review_fix(run_id: str) -> ReviewRun:
    """撤销 RepoGuard 已写回、但目标文件尚未被用户继续修改的补丁。"""

    try:
        return service.undo_fix(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


"""根据项目根目录计算 frontend 文件夹路径
    → 把该目录挂载到 FastAPI 的 /app 地址  → 开启 HTML 模式
    用户访问 /app：  自动读取 frontend/index.html
    页面继续加载：  frontend/app.js  frontend/styles.css
    前端只负责展示和发送 HTTP 请求 不负责判断 Finding 是否可信 不负责批准修复 不负责执行代码修改"""
FRONTEND_DIR = settings.project_root / "frontend"

app.mount("/app", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
