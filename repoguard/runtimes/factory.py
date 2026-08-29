"""Runtime 工厂和能力发现。"""

from __future__ import annotations

import importlib.util

from ..agent_core import model_configured
from .base import ReviewRuntime
from .claude_sdk_runtime import ClaudeSdkReviewRuntime, claude_configuration_status
from .langgraph_runtime import LangGraphReviewRuntime
from .native import NativeReviewRuntime


def build_runtime(name: str) -> ReviewRuntime:
    """把用户输入的名称和常见别名映射为 Runtime 实例。"""

    normalized = name.strip().lower()
    if normalized in {"native", "self", "custom"}:
        return NativeReviewRuntime()
    if normalized == "langgraph":
        return LangGraphReviewRuntime()
    if normalized in {"claude", "claude_sdk", "claude-agent-sdk"}:
        return ClaudeSdkReviewRuntime()
    raise KeyError(name)


def runtime_capabilities() -> list[dict]:
    """返回只读能力快照；不会为了探测状态而调用模型。"""

    claude_configured, claude_mode = claude_configuration_status()
    return [
        {
            "name": "native",
            "available": True,
            "configured": model_configured("NATIVE_AGENT"),
            "role": "Self-developed model/tool loop with working memory and repair retries",
        },
        {
            "name": "langgraph",
            "available": importlib.util.find_spec("langgraph") is not None,
            "configured": model_configured("LANGGRAPH_AGENT"),
            "role": "Conditional state graph for investigation, tools and verification retries",
        },
        {
            "name": "claude_sdk",
            "available": importlib.util.find_spec("claude_agent_sdk") is not None,
            "configured": claude_configured,
            "connection_mode": claude_mode,
            "role": "Claude SDK autonomous review and repair through controlled MCP tools",
        },
    ]
