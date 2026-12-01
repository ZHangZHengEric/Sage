"""Opt-in hosted You.com MCP search/extract through Sage's v2 catalog and executor.

Run from the repository root: python -m examples.v2.youcom_mcp
This is an explicit host-side tool call demo, without a model or agent loop.
Without a key it uses https://api.you.com/mcp/free. Set YDC_API_KEY to use
https://api.you.com/mcp with an Authorization: Bearer header.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import uuid4

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from pydantic import SecretStr

from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.tool import McpServerConfig, McpToolPlugin, ToolCall

FREE_ENDPOINT = "https://api.you.com/mcp/free"
KEYED_ENDPOINT = "https://api.you.com/mcp"
USER_AGENT = "Sage/1.1.0 (You.com MCP example)"
SEARCH_TOOL = "mcp_youcom_you_search"
EXTRACT_TOOL = "mcp_youcom_you_extract"


@asynccontextmanager
async def youcom_session(config: McpServerConfig):
    """Use the SDK transport with a project identity and the optional Bearer key."""
    headers = {"User-Agent": USER_AGENT}
    if config.api_key is not None:
        headers["Authorization"] = f"Bearer {config.api_key.get_secret_value()}"
    async with streamablehttp_client(
        cast("str", config.url),
        headers=headers,
        timeout=config.timeout_seconds,
        sse_read_timeout=config.timeout_seconds,
    ) as (read, write, _), ClientSession(read, write) as session:
        await asyncio.wait_for(session.initialize(), config.timeout_seconds)
        yield session


def create_plugin(api_key: str | None = None) -> McpToolPlugin:
    """Free keyless endpoint without a key; authenticated /mcp when one is supplied."""
    key = SecretStr(api_key) if api_key else None
    return McpToolPlugin(
        (McpServerConfig(
            name="youcom", protocol="streamable_http",
            url=KEYED_ENDPOINT if key else FREE_ENDPOINT, api_key=key,
        ),),
        session_factory=youcom_session,
    )


async def run(query: str, fetch_url: str | None = None, api_key: str | None = None) -> None:
    plugin = create_plugin(api_key)
    run_id = str(uuid4())
    context = RequestContext(actor=ActorRef(
        principal_id="youcom-example", principal_type=PrincipalType.USER,
    ))
    try:
        tools = {tool.name: tool for tool in await plugin.list_tools(run_id=run_id)}
        requests: list[tuple[str, dict[str, Any]]] = [(SEARCH_TOOL, {"query": query})]
        if fetch_url:
            # Keyless you-extract accepts only url; extra extract fields are dropped
            # without a key, so this example always sends url alone.
            requests.append((EXTRACT_TOOL, {"url": fetch_url}))
        for name, arguments in requests:
            if name not in tools:
                raise RuntimeError(f"You.com MCP did not advertise {name}")
            result = await plugin.execute(ToolCall(
                tool_call_id=str(uuid4()), tool_name=name,
                arguments=arguments,
                operation_id=str(uuid4()), idempotency_key=str(uuid4()),
                owner_run_id=run_id,
            ), context)
            print(result.model_dump_json(indent=2))
            if result.error:
                raise RuntimeError(result.error.message)
    finally:
        await plugin.release_run(run_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="?", default="Python asyncio TaskGroup documentation")
    parser.add_argument("--fetch-url", help="Also extract this HTTP(S) URL as markdown")
    args = parser.parse_args()
    asyncio.run(run(args.query, args.fetch_url, os.environ.get("YDC_API_KEY") or None))


if __name__ == "__main__":
    main()
