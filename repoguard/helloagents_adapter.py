"""HelloAgents 1.0 工具适配层。"""

from __future__ import annotations

from typing import Any

from .models import ReviewRequest


def build_helloagents_registry(service: Any):
    """构造只包含 RepoGuard 审查工具的 HelloAgents ToolRegistry。"""

    try:
        from hello_agents.tools import Tool, ToolParameter, ToolRegistry, ToolResponse
    except ImportError as exc:
        raise RuntimeError(
            "HelloAgents 1.0 is not installed. Install the pinned dependency in requirements.txt."
        ) from exc

    class ReviewRepositoryTool(Tool):
        """面向 HelloAgents 的只读 Python 仓库审查工具。"""

        def __init__(self) -> None:
            """声明工具名称和模型可见描述。"""

            super().__init__(
                name="review_python_repository",
                description=(
                    "Read-only Python Git repository review. Returns structured findings and "
                    "never modifies the repository."
                ),
            )

        def get_parameters(self):
            """返回模型调用所需的 Tool Schema。"""

            return [
                ToolParameter(
                    name="repository",
                    type="string",
                    description="Absolute path to a local Git repository",
                    required=True,
                ),
                ToolParameter(
                    name="runtime",
                    type="string",
                    description="native, langgraph, or claude_sdk",
                    required=False,
                    default="native",
                ),
            ]

        def run(self, parameters: dict[str, Any]):
            """调用共享 ReviewService，并转换为 HelloAgents ToolResponse。"""

            try:
                run = service.review(
                    ReviewRequest(
                        repository=str(parameters["repository"]),
                        runtime=str(parameters.get("runtime") or "native"),
                    )
                )
                return ToolResponse.success(
                    text=(
                        f"Review {run.run_id}: {len(run.findings)} findings, "
                        f"status={run.status.value}"
                    ),
                    data=run.model_dump(mode="json"),
                )
            except Exception as exc:
                return ToolResponse.error(code="REVIEW_FAILED", message=str(exc))

    registry = ToolRegistry()
    registry.register_tool(ReviewRepositoryTool())
    return registry
