"""Keyless search/extract through Sage's v2 MCP catalog and executor with WebRouter.

Run from an empty directory (see WEBROUTER_SEARCH.md):
python -m examples.v2.webrouter_search
This is an explicit host-side tool call demo, without a model or agent loop.
WebRouter's MCP server runs locally over stdio in its own environment; it is not
installed into Sage's environment.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client import stdio as mcp_stdio

from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.tool import McpServerConfig, McpToolPlugin, ToolCall, ToolExecutionResult

DEFAULT_COMMAND = "web-router-mcp"
TESTED_VERSION = "0.17.0"
INSTALL_HINT = f"uv tool install 'webrouter[mcp]=={TESTED_VERSION}'"
SEARCH_TOOL = "mcp_webrouter_search"
EXTRACT_TOOL = "mcp_webrouter_extract"
CAPABILITIES_URI = "web-router://capabilities"
STARTUP_TIMEOUT_SECONDS = 60
# Upper bound for one search or extract call, including WebRouter's fallback
# across providers. Without it the MCP bridge allows up to 7200 seconds.
CALL_TIMEOUT_SECONDS = 120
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


class KeySourceError(RuntimeError):
    """The server is not the tested release, or its key report fails the check."""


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


def check_key_report(version: str, capabilities: str, env_file: str | None) -> list[str]:
    """Fail closed unless the tested release reports keys only from ``env_file``.

    ``capabilities`` is the text of WebRouter's ``web-router://capabilities``
    resource. Its ``env`` field names the variables the server loaded from files
    (``loaded``: name -> file) and from its environment (``from_environment``),
    never their values. Returns the loaded variable names.
    """
    if version != TESTED_VERSION:
        raise KeySourceError(
            f"web-router-mcp reports version {version!r}; this example is tested "
            f"only with {TESTED_VERSION}: {INSTALL_HINT}"
        )
    try:
        env = json.loads(capabilities)["env"]
        loaded, from_environment = env["loaded"], env["from_environment"]
    except (ValueError, KeyError, TypeError) as exc:
        raise KeySourceError("web-router-mcp did not report its key sources") from exc
    if not isinstance(loaded, dict) or not isinstance(from_environment, list) or not all(
        isinstance(item, str) for item in [*loaded, *loaded.values(), *from_environment]
    ):
        raise KeySourceError("web-router-mcp reported malformed key sources")
    if from_environment:
        raise KeySourceError(
            f"web-router-mcp has keys in its environment: {', '.join(sorted(from_environment))}"
        )
    foreign = sorted(name for name, path in loaded.items() if path != env_file)
    if foreign:
        raise KeySourceError(
            f"web-router-mcp loaded keys from outside --env-file: {', '.join(foreign)}"
        )
    return sorted(loaded)


@asynccontextmanager
async def checked_session(config: McpServerConfig):
    """Open the server, check its key report on this same process, then hand it over.

    ``McpToolPlugin`` opens one session for discovery and one per tool call, each
    through this factory, so every process that discovers tools or serves a call
    is checked before it receives a query.
    """
    parameters = StdioServerParameters(
        command=config.command, args=list(config.args), env=dict(config.env),
    )
    refused = None
    async with mcp_stdio.stdio_client(parameters) as (read, write), \
            ClientSession(read, write) as session:
        info = await asyncio.wait_for(session.initialize(), config.timeout_seconds)
        resource = await asyncio.wait_for(
            session.read_resource(CAPABILITIES_URI), config.timeout_seconds,
        )
        text = getattr(resource.contents[0], "text", None) if resource.contents else None
        try:
            check_key_report(info.serverInfo.version, text, config.env.get(ENV_FILE_VAR))
        except KeySourceError as exc:
            refused = exc  # raised once the process is closed, outside the SDK's task group
        else:
            yield session
    if refused is not None:
        raise refused


def create_plugin(
    config_home: str,
    command: str = DEFAULT_COMMAND,
    args: tuple[str, ...] = (),
    env_file: str | None = None,
) -> McpToolPlugin:
    """Keyless by default; the server may load keys only from an explicit env_file."""
    return McpToolPlugin(
        (McpServerConfig(
            name="webrouter", protocol="stdio", command=command, args=args,
            env=server_env(config_home, env_file),
            timeout_seconds=STARTUP_TIMEOUT_SECONDS,
            call_timeout_seconds=CALL_TIMEOUT_SECONDS,
        ),),
        session_factory=checked_session,
    )


def resolve_command(command: str) -> str:
    found = shutil.which(command)
    if found is None:
        raise RuntimeError(
            f"{command!r} was not found. Install WebRouter's MCP server in its own "
            f"environment, for example: {INSTALL_HINT}"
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
