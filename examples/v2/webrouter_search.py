"""Keyless search/extract through Sage's v2 MCP catalog and executor with WebRouter.

Run from the repository root: python -m examples.v2.webrouter_search
This is an explicit host-side tool call demo, without a model or agent loop.
WebRouter's MCP server runs locally over stdio in its own environment; it is not
installed into Sage's environment (see WEBROUTER_SEARCH.md).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import tempfile
from uuid import uuid4

from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.tool import McpServerConfig, McpToolPlugin, ToolCall, ToolExecutionResult

DEFAULT_COMMAND = "web-router-mcp"
SEARCH_TOOL = "mcp_webrouter_search"
EXTRACT_TOOL = "mcp_webrouter_extract"
ENV_FILE_VAR = "WEB_ROUTER_ENV_FILE"
# WebRouter's own switches for the places its MCP server may load keys from.
# Without them it would also read a .env in Sage's working directory, which
# usually holds Sage's model keys, and a remembered file from earlier sessions.
KEY_SOURCE_SWITCHES = {
    "WEB_ROUTER_MCP_CWD_ENV": "off",
    "WEB_ROUTER_MCP_REMEMBERED_ENV": "off",
    "WEB_ROUTER_MCP_LOAD_ENV": "off",
}
# Where WebRouter looks for its per-user .env, per platform.
CONFIG_ROOT_VARS = ("HOME", "XDG_CONFIG_HOME", "APPDATA", "USERPROFILE")


def server_env(config_home: str, env_file: str | None = None) -> dict[str, str]:
    """Environment for the server process: no inherited keys, an empty config home.

    The MCP SDK starts stdio servers with only a short list of variables (such
    as PATH) plus these, so provider keys in Sage's own environment are not
    passed on. Keys are read only from ``env_file`` when one is given.
    """
    env = {name: config_home for name in CONFIG_ROOT_VARS}
    env.update(KEY_SOURCE_SWITCHES)
    if env_file:
        env[ENV_FILE_VAR] = os.path.abspath(env_file)
    return env


def create_plugin(
    config_home: str,
    command: str = DEFAULT_COMMAND,
    args: tuple[str, ...] = (),
    env_file: str | None = None,
) -> McpToolPlugin:
    """Keyless by default; the server reads keys only from an explicit env_file."""
    return McpToolPlugin((McpServerConfig(
        name="webrouter", protocol="stdio", command=command, args=args,
        env=server_env(config_home, env_file), timeout_seconds=60,
    ),))


def resolve_command(command: str) -> str:
    found = shutil.which(command)
    if found is None:
        raise RuntimeError(
            f"{command!r} was not found. Install WebRouter's MCP server in its own "
            "environment, for example: uv tool install 'webrouter[mcp]>=0.17'"
        )
    return found


async def run(
    query: str,
    fetch_url: str | None = None,
    command: str = DEFAULT_COMMAND,
    args: tuple[str, ...] = (),
    env_file: str | None = None,
) -> list[ToolExecutionResult]:
    results = []
    with tempfile.TemporaryDirectory(prefix="sage-webrouter-") as config_home:
        plugin = create_plugin(config_home, command, args, env_file)
        run_id = str(uuid4())
        context = RequestContext(actor=ActorRef(
            principal_id="webrouter-example", principal_type=PrincipalType.USER,
        ))
        try:
            tools = {tool.name for tool in await plugin.list_tools(run_id=run_id)}
            requests = [(SEARCH_TOOL, {"query": query, "max_results": 5})]
            if fetch_url:
                requests.append((EXTRACT_TOOL, {"urls": [fetch_url]}))
            for name, arguments in requests:
                if name not in tools:
                    raise RuntimeError(f"WebRouter did not advertise {name}")
                result = await plugin.execute(ToolCall(
                    tool_call_id=str(uuid4()), tool_name=name, arguments=arguments,
                    operation_id=str(uuid4()), idempotency_key=str(uuid4()),
                    owner_run_id=run_id,
                ), context)
                print(result.model_dump_json(indent=2))
                if result.error:
                    raise RuntimeError(result.error.message)
                results.append(result)
        finally:
            await plugin.release_run(run_id)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="?", default="Python asyncio TaskGroup documentation")
    parser.add_argument("--fetch-url", help="Also read this HTTP(S) URL as markdown")
    parser.add_argument(
        "--command", default=DEFAULT_COMMAND,
        help="WebRouter MCP server executable (default: web-router-mcp on PATH)",
    )
    parser.add_argument(
        "--env-file",
        help="Optional .env with WebRouter provider keys; keys found there are used and billed",
    )
    options = parser.parse_args()
    asyncio.run(run(
        options.query, options.fetch_url, resolve_command(options.command),
        env_file=options.env_file,
    ))


if __name__ == "__main__":
    main()
