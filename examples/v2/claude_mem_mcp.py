"""Opt-in Claude-Mem persistent cross-session memory demo for Sage v2.

Run from the repository root:
  python -m examples.v2.claude_mem_mcp --project my-project --query "architecture"
  python -m examples.v2.claude_mem_mcp --transport mcp-http --project my-project --query "architecture"

Supports both the local Claude-Mem worker (``http://127.0.0.1:37777``) via
``ClaudeMemToolPlugin`` and MCP transports (pinned local stdio
``npx -y claude-mem@17.18.1 mcp`` or hosted Streamable HTTP
``https://cmem.ai/api/mcp`` with zero static API keys).
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any, Literal
from uuid import uuid4

from sagents.v2.contracts.items import JsonBlock, TextBlock
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.tool import McpToolPlugin, ToolCall, ToolExecutionResult
from sagents.v2.tool.plugins.claude_mem import (
    DEFAULT_WORKER_URL,
    HOSTED_MCP_URL,
    PINNED_STDIO_MCP,
    ClaudeMemClient,
    ClaudeMemToolPlugin,
    create_claude_mem_mcp_plugin,
    validate_project,
)


DEFAULT_PROJECT = "sage-demo"
DEFAULT_QUERY = "architecture decision"


def _extract_payload(result: ToolExecutionResult) -> dict[str, Any]:
    for block in result.content:
        if isinstance(block, JsonBlock) and isinstance(block.value, dict):
            return block.value
    for block in result.content:
        if isinstance(block, TextBlock):
            try:
                decoded = json.loads(block.text)
            except ValueError:
                continue
            if isinstance(decoded, dict):
                return decoded
    return {}


async def run_worker_recall(
    *,
    project: str,
    query: str,
    worker_url: str = DEFAULT_WORKER_URL,
    limit: int = 5,
) -> dict[str, Any]:
    """Run read-only health check and 3-step progressive disclosure via ClaudeMemToolPlugin."""
    clean_project = validate_project(project)
    plugin = ClaudeMemToolPlugin(client=ClaudeMemClient(base_url=worker_url))
    run_id = str(uuid4())
    context = RequestContext(
        actor=ActorRef(
            principal_id="claude-mem-example",
            principal_type=PrincipalType.USER,
        )
    )
    try:
        health_res = await plugin.execute(
            ToolCall(
                tool_call_id=str(uuid4()),
                tool_name="claude_mem_health",
                arguments={},
                operation_id=str(uuid4()),
                idempotency_key=str(uuid4()),
                owner_run_id=run_id,
            ),
            context,
        )
        health = _extract_payload(health_res)
        if not health.get("ok"):
            return {
                "mode": "worker",
                "offline": True,
                "project": clean_project,
                "health": health,
                "observations": [],
            }
        recall_res = await plugin.execute(
            ToolCall(
                tool_call_id=str(uuid4()),
                tool_name="claude_mem_recall",
                arguments={"query": query, "project": clean_project, "limit": limit},
                operation_id=str(uuid4()),
                idempotency_key=str(uuid4()),
                owner_run_id=run_id,
            ),
            context,
        )
        if recall_res.error:
            raise RuntimeError(recall_res.error.message)
        recall = _extract_payload(recall_res)
        return {
            "mode": "worker",
            "offline": bool(recall.get("offline", False)),
            "project": clean_project,
            "health": health,
            "observations": recall.get("observations", []),
        }
    finally:
        await plugin.release_run(run_id)


async def run_mcp_discovery(
    *,
    transport: Literal["stdio", "streamable_http"] = "stdio",
    url: str = HOSTED_MCP_URL,
) -> dict[str, Any]:
    """List advertised Claude-Mem MCP tools through Sage's McpToolPlugin."""
    plugin: McpToolPlugin = create_claude_mem_mcp_plugin(transport=transport, url=url)
    run_id = str(uuid4())
    try:
        tools = await plugin.list_tools(run_id=run_id)
        return {
            "mode": f"mcp:{transport}",
            "pinned_stdio": PINNED_STDIO_MCP,
            "hosted_url": HOSTED_MCP_URL,
            "tools": [tool.name for tool in tools],
        }
    finally:
        await plugin.release_run(run_id)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Opt-in Claude-Mem progressive disclosure demo for Sage v2.",
    )
    parser.add_argument("--project", default=DEFAULT_PROJECT, help="Isolated project name.")
    parser.add_argument("--query", default=DEFAULT_QUERY, help="Search query.")
    parser.add_argument("--limit", type=int, default=5, help="Max results.")
    parser.add_argument("--worker-url", default=DEFAULT_WORKER_URL, help="Worker URL.")
    parser.add_argument(
        "--transport",
        choices=("worker", "mcp-stdio", "mcp-http"),
        default="worker",
        help="Backend mode.",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.transport == "worker":
        output = asyncio.run(
            run_worker_recall(
                project=args.project,
                query=args.query,
                worker_url=args.worker_url,
                limit=args.limit,
            )
        )
    elif args.transport == "mcp-stdio":
        output = asyncio.run(run_mcp_discovery(transport="stdio"))
    else:
        output = asyncio.run(run_mcp_discovery(transport="streamable_http"))
    print(json.dumps(output, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
