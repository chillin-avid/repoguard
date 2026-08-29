"""Claude Agent SDK 到非 Claude 模型的本地协议桥。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import settings

CCR_PACKAGE = "@musistudio/claude-code-router@1.0.73"
LOCAL_ROUTER_KEY = "repoguard-local-router"


@dataclass(frozen=True, slots=True)
class ClaudeConnection:
    """SDK 最终需要的地址、密钥、模型和连接模式。"""

    base_url: str
    api_key: str = field(repr=False)
    model: str
    mode: str


def claude_configuration_status() -> tuple[bool, str]:
    """只检查配置完整性，不启动 Router，供 /api/runtimes 和 doctor 使用。"""

    direct_values = (
        os.getenv("ANTHROPIC_BASE_URL", "").strip(),
        os.getenv("ANTHROPIC_API_KEY", "").strip(),
        os.getenv("CLAUDE_COMPAT_MODEL", "").strip(),
    )
    if all(direct_values):
        return True, "anthropic-compatible"
    if any(direct_values):
        return False, "incomplete-direct-config"
    llm_values = (
        os.getenv("LLM_BASE_URL", "").strip(),
        os.getenv("LLM_API_KEY", "").strip(),
        os.getenv("LLM_MODEL_ID", "").strip(),
    )
    auto_router = os.getenv("CLAUDE_SDK_AUTO_ROUTER", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if all(llm_values) and auto_router:
        return True, "claude-code-router"
    return False, "missing-model-config"


def resolve_claude_connection() -> ClaudeConnection:
    """优先返回原生兼容连接，否则准备并启动固定版本本地 Router。"""

    # 三个 ANTHROPIC_* 必须同时存在；部分配置通常是用户写漏了，不能静默猜测。
    direct = {
        "base_url": os.getenv("ANTHROPIC_BASE_URL", "").strip(),
        "api_key": os.getenv("ANTHROPIC_API_KEY", "").strip(),
        "model": os.getenv("CLAUDE_COMPAT_MODEL", "").strip(),
    }
    if all(direct.values()):
        return ClaudeConnection(**direct, mode="anthropic-compatible")
    if any(direct.values()):
        missing = [name for name, value in direct.items() if not value]
        raise RuntimeError("Claude SDK direct configuration is incomplete: " + ", ".join(missing))

    if os.getenv("CLAUDE_SDK_AUTO_ROUTER", "true").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        raise RuntimeError("Claude SDK auto-router is disabled and no direct endpoint is set.")

    llm_base_url = os.getenv("LLM_BASE_URL", "").strip()
    llm_api_key = os.getenv("LLM_API_KEY", "").strip()
    llm_model = os.getenv("LLM_MODEL_ID", "").strip()
    missing = [
        name
        for name, value in (
            ("LLM_BASE_URL", llm_base_url),
            ("LLM_API_KEY", llm_api_key),
            ("LLM_MODEL_ID", llm_model),
        )
        if not value
    ]
    if missing:
        raise RuntimeError("Claude SDK local router requires: " + ", ".join(missing))

    port = int(os.getenv("CLAUDE_ROUTER_PORT", "3457"))
    router_home = settings.data_dir / "claude_router" / "home"

    # 每次解析都刷新配置，使用户修改 .env 后无需手工编辑 Router JSON。
    _write_router_config(
        router_home=router_home,
        port=port,
        llm_base_url=llm_base_url,
        llm_api_key=llm_api_key,
        llm_model=llm_model,
    )
    _ensure_router_running(router_home, port)
    return ClaudeConnection(
        base_url=f"http://127.0.0.1:{port}",
        api_key=LOCAL_ROUTER_KEY,
        model=llm_model,
        mode="claude-code-router",
    )


def _write_router_config(
    *,
    router_home: Path,
    port: int,
    llm_base_url: str,
    llm_api_key: str,
    llm_model: str,
) -> Path:
    """把 OpenAI-compatible 模型配置转换成 CCR 配置文件。"""

    config_dir = router_home / ".claude-code-router"
    config_dir.mkdir(parents=True, exist_ok=True)
    endpoint = os.getenv("LLM_CHAT_COMPLETIONS_URL", "").strip()
    if not endpoint:
        endpoint = f"{llm_base_url.rstrip('/')}/chat/completions"
    is_deepseek = "deepseek" in f"{llm_base_url} {llm_model}".lower()
    transformer = "deepseek" if is_deepseek else "openai"
    provider_name = "repoguard_llm"
    route = f"{provider_name},{llm_model}"
    config = {
        "LOG": False,
        "HOST": "127.0.0.1",
        "PORT": port,
        "APIKEY": LOCAL_ROUTER_KEY,
        "API_TIMEOUT_MS": int(os.getenv("LLM_TIMEOUT", "120")) * 1000,
        "NON_INTERACTIVE_MODE": True,
        "Providers": [
            {
                "name": provider_name,
                "api_base_url": endpoint,
                "api_key": llm_api_key,
                "models": [llm_model],
                # DeepSeek 已有原生工具调用；额外 tooluse transformer 会造成重复执行。
                "transformer": {"use": [transformer]},
            }
        ],
        "Router": {
            "default": route,
            "background": route,
            "think": route,
            "longContext": route,
            "longContextThreshold": 60000,
        },
    }
    config_path = config_dir / "config.json"
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return config_path


def _ensure_router_running(router_home: Path, port: int) -> None:
    """若端口未监听，则后台启动固定版本 CCR 并等待最多 30 秒。"""

    if _port_is_open(port):
        return
    npx = shutil.which("npx.cmd") or shutil.which("npx")
    if not npx:
        raise RuntimeError("Node.js npx was not found; cannot start Claude Code Router.")
    env = os.environ.copy()
    # 独立 HOME 让 CCR 只读取本项目生成的配置，不污染用户全局 Claude 配置。
    env["HOME"] = str(router_home)
    env["USERPROFILE"] = str(router_home)
    env["SERVICE_PORT"] = str(port)
    command = [npx, "--yes", CCR_PACKAGE]
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess,
        "CREATE_NEW_PROCESS_GROUP",
        0,
    )
    process = subprocess.Popen(  # noqa: S603
        [*command, "start"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
        creationflags=creation_flags,
    )
    deadline = time.monotonic() + 30
    # 不依赖 ccr status 的文本和退出码，直接以本地 TCP 端口作为就绪信号。
    while time.monotonic() < deadline:
        if _port_is_open(port):
            return
        if process.poll() is not None:
            raise RuntimeError(
                f"Claude Code Router exited during startup with code {process.returncode}."
            )
        time.sleep(0.5)
    process.terminate()
    raise RuntimeError("Claude Code Router did not become ready within 30 seconds.")


def _port_is_open(port: int) -> bool:
    """快速探测 Router TCP 端口，不发送任何 API 请求或密钥。"""

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False
