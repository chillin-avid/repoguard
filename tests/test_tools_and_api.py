"""FastAPI 健康检查、Runtime 发现和静态前端入口测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from repoguard.api import app
from repoguard.runtimes import runtime_capabilities


def test_health_and_runtime_introspection() -> None:
    """API 应在线并暴露三套预期 Runtime 名称。"""

    client = TestClient(app)
    assert client.get("/health").json()["status"] == "healthy"
    names = {item["name"] for item in client.get("/api/runtimes").json()["runtimes"]}
    assert names == {"native", "langgraph", "claude_sdk"}


def test_visual_console_is_served_as_the_default_page() -> None:
    """根地址应跳转到包含 RepoGuard 核心文案的控制台。"""

    client = TestClient(app)
    redirect = client.get("/", follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "/app/"
    page = client.get("/app/")
    assert page.status_code == 200
    assert "RepoGuard" in page.text
    assert "自动修复有边界" in page.text


def test_native_runtime_is_always_available() -> None:
    """Native 无可选依赖，任何安装状态下都必须可用。"""

    capabilities = {item["name"]: item for item in runtime_capabilities()}
    assert capabilities["native"]["available"]
