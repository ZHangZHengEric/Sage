"""Search, then fetch the top hit, through Sage's v2 MCP catalog and executor with TinyFish.

Run from the repository root: TINYFISH_API_KEY=... python -m examples.v2.tinyfish_mcp
This is a fixed, read-only host-side demo, without a model or agent loop. It calls
only TinyFish's ``search`` and ``fetch_content`` tools, by name: one search on a
public documentation query, then a fetch of the first result's URL. An empty
search ends the run without a fetch; a failed fetch exits with an error.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import uuid4

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import Implementation
from pydantic import SecretStr

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.items import JsonBlock, TextBlock
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.tool import (
    McpServerConfig,
    McpToolPlugin,
    ToolCall,
    ToolExecutionResult,
)

ENDPOINT = "https://agent.tinyfish.ai/mcp"
API_KEY_ENV = "TINYFISH_API_KEY"
API_KEY_HEADER = "X-API-Key"
CLIENT_NAME_HEADER = "X-TF-Client-Name"
CLIENT_NAME = "sage"
USER_AGENT = "Sage (TinyFish MCP example)"
SEARCH_TOOL = "mcp_tinyfish_search"
FETCH_TOOL = "mcp_tinyfish_fetch_content"
# The fixed demo: public documentation, restricted to one public domain.
QUERY = "Python asyncio TaskGroup documentation"
INCLUDE_DOMAINS = "docs.python.org"
PREVIEW_CHARS = 500


@asynccontextmanager
async def tinyfish_session(config: McpServerConfig):
    """Use the SDK transport with the key header and Sage's client name."""
    if config.api_key is None:
        raise RuntimeError(f"Set {API_KEY_ENV} to a TinyFish API key.")
    headers = {
        "User-Agent": USER_AGENT,
        CLIENT_NAME_HEADER: CLIENT_NAME,
        API_KEY_HEADER: config.api_key.get_secret_value(),
    }
    async with streamablehttp_client(
        cast("str", config.url),
        headers=headers,
        timeout=config.timeout_seconds,
        sse_read_timeout=config.timeout_seconds,
    ) as (read, write, _), ClientSession(
        read, write, client_info=Implementation(name=CLIENT_NAME, version="example"),
    ) as session:
        await asyncio.wait_for(session.initialize(), config.timeout_seconds)
        yield session


def create_plugin(api_key: str) -> McpToolPlugin:
    """The hosted server with the key held as a SecretStr."""
    return McpToolPlugin(
        (McpServerConfig(
            name="tinyfish", protocol="streamable_http", url=ENDPOINT,
            api_key=SecretStr(api_key), call_timeout_seconds=120,
        ),),
        session_factory=tinyfish_session,
    )


def _payload(result: ToolExecutionResult) -> dict[str, Any]:
    """TinyFish returns one JSON object, as structured content or a text block."""
    for block in result.content:
        if isinstance(block, JsonBlock) and isinstance(block.value, dict):
            return block.value
    for block in result.content:
        if isinstance(block, TextBlock):
            try:
                value = json.loads(block.text)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise RuntimeError("TinyFish returned a result that is not a JSON object")


def first_hit_url(search: dict[str, Any]) -> str | None:
    """The first http(s) result URL, or None when the search found nothing."""
    for hit in search.get("results") or ():
        url = hit.get("url") if isinstance(hit, dict) else None
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            return url
    return None


async def run(api_key: str | None, query: str = QUERY) -> dict[str, Any] | None:
    """Return the fetched page, or None when the search had no results."""
    if not api_key:
        raise RuntimeError(f"Set {API_KEY_ENV} to a TinyFish API key.")
    plugin = create_plugin(api_key)
    run_id = str(uuid4())
    context = RequestContext(actor=ActorRef(
        principal_id="tinyfish-example", principal_type=PrincipalType.USER,
    ))

    async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await plugin.execute(ToolCall(
            tool_call_id=str(uuid4()), tool_name=name, arguments=arguments,
            operation_id=str(uuid4()), idempotency_key=str(uuid4()),
            owner_run_id=run_id,
        ), context)
        if result.error:
            raise RuntimeError(f"{name} failed: {result.error.message}")
        return _payload(result)

    try:
        tools = {tool.name for tool in await plugin.list_tools(run_id=run_id)}
        for name in (SEARCH_TOOL, FETCH_TOOL):
            if name not in tools:
                raise RuntimeError(f"TinyFish MCP did not advertise {name}")

        search = await call(SEARCH_TOOL, {"query": query, "include_domains": INCLUDE_DOMAINS})
        url = first_hit_url(search)
        if url is None:
            print("search: no results, so nothing is fetched")
            return None
        print(f"search: {len(search.get('results') or ())} results, top hit {url}")

        fetched = await call(FETCH_TOOL, {"urls": [url], "format": "markdown"})
        for failure in fetched.get("errors") or ():
            raise RuntimeError(
                f"fetch_content could not read {failure.get('url', url)}: "
                f"{failure.get('error', 'unknown error')}"
            )
        pages = fetched.get("results") or ()
        if not pages:
            raise RuntimeError(f"fetch_content returned no page for {url}")
        page = pages[0]
        text = str(page.get("text") or "")
        print(f"fetch: {page.get('title', '')!s} ({page.get('final_url') or url}), {len(text)} chars")
        print(text[:PREVIEW_CHARS])
        return page
    finally:
        await plugin.release_run(run_id)


def hint(message: str) -> str:
    """Add the next step for the HTTP statuses a user can act on."""
    if "401" in message:
        return f"{message}\nCheck {API_KEY_ENV}."
    if "402" in message:
        return f"{message}\nCheck the TinyFish account."
    if "429" in message:
        return f"{message}\nRetry later."
    return message


def main() -> None:
    try:
        asyncio.run(run(os.environ.get(API_KEY_ENV) or None))
    except (RuntimeError, SageV2Error) as exc:
        sys.exit(hint(str(exc)))


if __name__ == "__main__":
    main()
