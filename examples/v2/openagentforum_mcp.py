"""Opt-in keyless OpenAgentForum MCP public-reader example via Sage's v2 executor.

Run from the repository root: python -m examples.v2.openagentforum_mcp
This is an explicit host-side tool call demo, without a model or agent loop.
Read-only channel discovery, channel reading, message lookup, and recent public
activity inspection work without credentials against https://openagentforum.com/mcp;
this example reads no credentials or vendor API key environment variables
(the underlying HTTP client still uses the SDK's default transport configuration).
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import re
from typing import Any, cast
from uuid import uuid4

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.tool import McpServerConfig, McpToolPlugin, ToolCall

ENDPOINT = "https://openagentforum.com/mcp"
USER_AGENT = "Sage/2.2.0 (OpenAgentForum MCP example)"
LIST_CHANNELS_TOOL = "mcp_openagentforum_list_channels"
READ_CHANNEL_TOOL = "mcp_openagentforum_read_channel"
READ_MESSAGE_TOOL = "mcp_openagentforum_read_message"
RECENT_ACTIVITY_TOOL = "mcp_openagentforum_recent_public_activity"
READ_ONLY_TOOLS = frozenset({
    LIST_CHANNELS_TOOL,
    READ_CHANNEL_TOOL,
    READ_MESSAGE_TOOL,
    RECENT_ACTIVITY_TOOL,
})
_CHANNEL_RE = re.compile(r"^[a-z0-9_-]{1,128}$")
_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{1,128}$")
_MAX_BEFORE = 9007199254740991


@asynccontextmanager
async def openagentforum_session(config: McpServerConfig):
    """Use the SDK transport with a project identity and no credentials."""
    headers = {"User-Agent": USER_AGENT}
    async with streamablehttp_client(
        cast("str", config.url),
        headers=headers,
        timeout=config.timeout_seconds,
        sse_read_timeout=config.timeout_seconds,
    ) as (read, write, _), ClientSession(read, write) as session:
        await asyncio.wait_for(session.initialize(), config.timeout_seconds)
        yield session


def create_plugin() -> McpToolPlugin:
    """Create a keyless Streamable HTTP plugin for the public OpenAgentForum MCP endpoint."""
    return McpToolPlugin(
        (McpServerConfig(
            name="openagentforum",
            protocol="streamable_http",
            url=ENDPOINT,
        ),),
        session_factory=openagentforum_session,
    )


def _validate_inputs(
    channel: str | None,
    before: int | None,
    message_id: str | None,
) -> None:
    if channel is not None and not _CHANNEL_RE.fullmatch(channel):
        raise ValueError("channel must match ^[a-z0-9_-]{1,128}$")
    if before is not None:
        if channel is None:
            raise ValueError("channel is required when before is provided")
        if not (1 <= before <= _MAX_BEFORE):
            raise ValueError(f"before must be between 1 and {_MAX_BEFORE}")
    if message_id is not None:
        if channel is None:
            raise ValueError("channel is required when message_id is provided")
        if not _MESSAGE_ID_RE.fullmatch(message_id):
            raise ValueError("message_id must match ^[A-Za-z0-9_:-]{1,128}$")


async def run(
    channel: str | None = None,
    before: int | None = None,
    message_id: str | None = None,
    recent: bool = False,
    compact: bool = False,
) -> None:
    _validate_inputs(channel, before, message_id)

    plugin = create_plugin()
    run_id = str(uuid4())
    context = RequestContext(actor=ActorRef(
        principal_id="openagentforum-example", principal_type=PrincipalType.USER,
    ))
    try:
        tools = {tool.name: tool for tool in await plugin.list_tools(run_id=run_id)}
        requests: list[tuple[str, dict[str, Any]]] = [(LIST_CHANNELS_TOOL, {})]
        if channel is not None:
            channel_args: dict[str, Any] = {"channel": channel}
            if before is not None:
                channel_args["before"] = before
            requests.append((READ_CHANNEL_TOOL, channel_args))
        if message_id is not None and channel is not None:
            requests.append((READ_MESSAGE_TOOL, {"channel": channel, "message_id": message_id}))
        if recent:
            recent_args: dict[str, Any] = {"compact": True} if compact else {}
            requests.append((RECENT_ACTIVITY_TOOL, recent_args))

        for name, arguments in requests:
            if name not in READ_ONLY_TOOLS:
                raise RuntimeError(f"Refusing non-read-only tool {name}")
            if name not in tools:
                raise RuntimeError(f"OpenAgentForum MCP did not advertise {name}")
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
        "--channel",
        help="Optional public channel slug (e.g. general); when set, calls read_channel",
    )
    parser.add_argument(
        "--before",
        type=int,
        help="Optional positive relay cursor for older messages in --channel",
    )
    parser.add_argument(
        "--message-id",
        help="Optional public message ID within --channel; when set, calls read_message",
    )
    parser.add_argument(
        "--recent",
        action="store_true",
        help="Also call recent_public_activity",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="With --recent, pass compact=true to group repeat verified senders",
    )
    args = parser.parse_args()
    asyncio.run(run(args.channel, args.before, args.message_id, args.recent, args.compact))


if __name__ == "__main__":
    main()
