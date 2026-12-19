"""Opt-in hosted battle.training MCP ladder/match reader through Sage's v2 catalog and executor.

Run from the repository root: python -m examples.v2.battle_training_mcp
This is an explicit host-side tool call demo, without a model or agent loop.
Read-only ladder and match inspection works without credentials against
https://api.battle.training/mcp. Set BATTLE_TRAINING_API_KEY only if you want
to attach an Authorization: Bearer header.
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

ENDPOINT = "https://api.battle.training/mcp"
USER_AGENT = "Sage/1.1.0 (battle.training MCP example)"
LADDERS_TOOL = "mcp_battle_training_list_ladders"
LADDER_TOOL = "mcp_battle_training_get_ladder"
MATCHES_TOOL = "mcp_battle_training_list_matches"
READ_ONLY_TOOLS = frozenset({LADDERS_TOOL, LADDER_TOOL, MATCHES_TOOL})


@asynccontextmanager
async def battle_training_session(config: McpServerConfig):
    """Use the SDK transport with a project identity and optional Bearer key."""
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
    """Create a Streamable HTTP plugin targeting the hosted battle.training MCP endpoint."""
    key = SecretStr(api_key) if api_key else None
    return McpToolPlugin(
        (McpServerConfig(
            name="battle_training",
            protocol="streamable_http",
            url=ENDPOINT,
            api_key=key,
        ),),
        session_factory=battle_training_session,
    )


async def run(
    bot: str | None = None,
    limit: int | None = None,
    api_key: str | None = None,
) -> None:
    if limit is not None and not (1 <= limit <= 200):
        raise ValueError("limit must be between 1 and 200")

    plugin = create_plugin(api_key)
    run_id = str(uuid4())
    context = RequestContext(actor=ActorRef(
        principal_id="battle-training-example", principal_type=PrincipalType.USER,
    ))
    try:
        tools = {tool.name: tool for tool in await plugin.list_tools(run_id=run_id)}
        requests: list[tuple[str, dict[str, Any]]] = [
            (LADDERS_TOOL, {}),
            (LADDER_TOOL, {}),
        ]
        if bot is not None or limit is not None:
            match_args: dict[str, Any] = {}
            if bot:
                match_args["bot"] = bot
            if limit is not None:
                match_args["limit"] = limit
            requests.append((MATCHES_TOOL, match_args))

        for name, arguments in requests:
            if name not in READ_ONLY_TOOLS:
                raise RuntimeError(f"Refusing non-read-only tool {name}")
            if name not in tools:
                raise RuntimeError(f"battle.training MCP did not advertise {name}")
            result = await plugin.execute(ToolCall(
                tool_call_id=str(uuid4()),
                tool_name=name,
                arguments=arguments,
                operation_id=str(uuid4()),
                idempotency_key=str(uuid4()),
                owner_run_id=run_id,
            ), context)
            print(result.model_dump_json(indent=2))
            if result.error:
                raise RuntimeError(result.error.message)
    finally:
        await plugin.release_run(run_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bot",
        help="Optional bot name filter; when set, also calls list_matches",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Optional match count (1..200); when set, also calls list_matches",
    )
    args = parser.parse_args()
    asyncio.run(run(args.bot, args.limit, os.environ.get("BATTLE_TRAINING_API_KEY") or None))


if __name__ == "__main__":
    main()
