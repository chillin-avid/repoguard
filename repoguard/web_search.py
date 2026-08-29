"""编程 Agent 使用的轻量网页搜索适配器。"""

from __future__ import annotations

import os
from typing import Protocol
from urllib.parse import urlparse

import httpx

from .models import ExternalEvidence


class WebSearchProvider(Protocol):
    """网页搜索器的统一接口，测试可以注入不访问网络的假实现。"""

    def search(self, query: str, *, max_results: int = 5) -> list[ExternalEvidence]:
        """接收搜索词和结果上限，返回结构化网页摘要。"""

        ...


class TavilyWebSearch:
    """调用 Tavily，并把供应商结果转换成项目统一数据。"""

    endpoint = "https://api.tavily.com/search"

    def __init__(self, api_key: str | None = None) -> None:
        """优先使用传入密钥，否则读取 TAVILY_API_KEY。"""

        self.api_key = (api_key or os.getenv("TAVILY_API_KEY", "")).strip()
        if not self.api_key:
            raise RuntimeError("TAVILY_API_KEY is not configured")

    def search(self, query: str, *, max_results: int = 5) -> list[ExternalEvidence]:
        """执行一次有数量和超时限制的网页搜索。"""

        response = httpx.post(
            self.endpoint,
            json={
                "api_key": self.api_key,
                "query": query,
                "max_results": max(1, min(max_results, 5)),
                "search_depth": "advanced",
            },
            timeout=30,
        )
        response.raise_for_status()
        evidence: list[ExternalEvidence] = []
        for item in response.json().get("results", []):
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            evidence.append(
                ExternalEvidence(
                    claim=str(item.get("content") or item.get("title") or "")[:2000],
                    source_url=url,
                    source_type=source_type(url),
                    confidence=min(max(float(item.get("score") or 0.5), 0.0), 1.0),
                )
            )
        return evidence


def web_search_capability() -> dict[str, object]:
    """返回不包含密钥的网页搜索可用状态，供前端说明能力。"""

    available = bool(os.getenv("TAVILY_API_KEY", "").strip())
    return {
        "available": available,
        "provider": "tavily",
        "missing": [] if available else ["TAVILY_API_KEY"],
    }


def source_type(url: str) -> str:
    """根据网址粗略区分官方、维护者和普通网页来源。"""

    host = (urlparse(url).hostname or "").lower()
    official_hosts = {
        "docs.python.org",
        "python.org",
        "www.python.org",
        "nvd.nist.gov",
        "cve.org",
        "www.cve.org",
        "owasp.org",
        "www.owasp.org",
    }
    if host in official_hosts or host.startswith("docs."):
        return "official"
    if host in {"github.com", "gitlab.com"} or host.endswith(".readthedocs.io"):
        return "maintainer"
    return "web"


def source_title(url: str, summary: str) -> str:
    """优先使用摘要第一行，没有摘要时使用网址域名。"""

    first_line = summary.strip().splitlines()[0][:160] if summary.strip() else ""
    return first_line or (urlparse(url).hostname or url)[:160]
