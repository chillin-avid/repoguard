"""本地 Web 控制台启动器。"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import webbrowser
from urllib.error import URLError
from urllib.request import urlopen

import uvicorn

from .config import settings


def main() -> None:
    """打开浏览器并以前台方式运行本地 Uvicorn 服务。"""

    browser_host = (
        "127.0.0.1"
        if settings.app_host in {"0.0.0.0", "::"}  # noqa: S104 - display host only
        else settings.app_host
    )
    # 重复双击时扫描默认端口及备用端口，找到已有 RepoGuard 就直接打开。
    for existing_port in range(settings.app_port, settings.app_port + 21):
        existing_health = f"http://{browser_host}:{existing_port}/health"
        if _repoguard_is_ready(existing_health):
            _open_url(f"http://{browser_host}:{existing_port}/app/")
            return

    port = _available_port(settings.app_host, settings.app_port)
    url = f"http://{browser_host}:{port}/app/"
    health_url = f"http://{browser_host}:{port}/health"
    browser_thread = threading.Thread(
        target=_open_when_ready,
        args=(url, health_url),
        daemon=True,
        name="repoguard-browser",
    )
    browser_thread.start()
    uvicorn.run(
        "repoguard.api:app",
        host=settings.app_host,
        port=port,
        log_level="info",
    )


def _repoguard_is_ready(health_url: str) -> bool:
    """只把返回 RepoGuard 健康协议的端口认作已启动服务。"""

    try:
        with urlopen(health_url, timeout=0.6) as response:  # noqa: S310 - generated local URL
            payload = json.loads(response.read().decode("utf-8"))
            return response.status == 200 and payload.get("service") == "repoguard"
    except (OSError, URLError, ValueError, json.JSONDecodeError):
        return False


def _available_port(host: str, preferred: int) -> int:
    """优先使用配置端口；被其他程序占用时尝试后续 20 个端口。"""

    for port in range(preferred, preferred + 21):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((host, port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"No available local port from {preferred} to {preferred + 20}")


def _open_when_ready(url: str, health_url: str) -> None:
    """等待后端健康后再打开浏览器，避免慢机器先看到连接失败页面。"""

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _repoguard_is_ready(health_url):
            _open_url(url)
            return
        time.sleep(0.2)


def _open_url(url: str) -> None:
    """Windows 使用系统文件关联打开网址，其他系统退回 webbrowser。"""

    if os.name == "nt":
        os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
        return
    if not webbrowser.open(url):
        raise RuntimeError(f"Could not open the default browser: {url}")


if __name__ == "__main__":
    main()
