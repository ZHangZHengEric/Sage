"""Exercise the WebRouter example through the real Sage bridge and MCP SDK stdio transport.

A small fixture MCP server stands in for ``web-router-mcp`` and reports the
environment it was started with; no live network calls.
"""
from __future__ import annotations

import json
import os
import sys
import textwrap

import mcp.client.stdio as mcp_stdio
import pytest

from examples.v2 import webrouter_search as example
from sagents.v2.contracts.errors import SageV2Error

PARENT_KEY = "TAVILY_API_KEY"
PARENT_SECRET = "tvly-must-not-reach-the-server"
SERVER = textwrap.dedent('''
    import json, os, sys
    from mcp.server.fastmcp import FastMCP

    mode = sys.argv[1]
    if mode == "crash":
        sys.exit(3)
    server = FastMCP("fixture")
    WATCHED = ("HOME", "XDG_CONFIG_HOME", "APPDATA", "USERPROFILE",
               "WEB_ROUTER_MCP_CWD_ENV", "WEB_ROUTER_MCP_REMEMBERED_ENV",
               "WEB_ROUTER_MCP_LOAD_ENV", "WEB_ROUTER_ENV_FILE", "TAVILY_API_KEY")

    def seen(tool, arguments):
        return json.dumps({"tool": tool, "arguments": arguments,
                           "env": {name: os.environ.get(name) for name in WATCHED},
                           "home_exists": os.path.isdir(os.environ["HOME"])})

    @server.tool()
    def search(query: str, max_results: int = 10) -> str:
        if mode == "tool-error":
            raise ValueError("fixture search failure")
        return seen("search", {"query": query, "max_results": max_results})

    if mode != "no-extract":
        @server.tool()
        def extract(urls: list[str]) -> str:
            return seen("extract", {"urls": urls})

    server.run()
''')


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv(PARENT_KEY, PARENT_SECRET)
    path = tmp_path / "fixture_server.py"
    path.write_text(SERVER)
    # The SDK sends the server's stderr to sys.stderr, which has no file
    # descriptor under pytest's capture; give it a real file instead.
    errlog = (tmp_path / "server.err").open("w")
    original = mcp_stdio.stdio_client
    monkeypatch.setattr(
        mcp_stdio, "stdio_client",
        lambda parameters, errlog_=errlog: original(parameters, errlog=errlog_),
    )

    def launch(mode="ok"):
        return {"command": sys.executable, "args": (str(path), mode)}

    yield launch
    errlog.close()


def _payload(result):
    return json.loads(result.content[0].text)


@pytest.mark.asyncio
async def test_search_and_extract_run_keyless_in_an_empty_config_home(server, capsys):
    results = await example.run(
        "Python asyncio TaskGroup documentation", "https://example.org", **server(),
    )

    search, extract = (_payload(result) for result in results)
    assert search["tool"] == "search"
    assert search["arguments"] == {
        "query": "Python asyncio TaskGroup documentation", "max_results": 5,
    }
    assert extract["arguments"] == {"urls": ["https://example.org"]}
    env = search["env"]
    assert env[PARENT_KEY] is None
    assert env["WEB_ROUTER_ENV_FILE"] is None
    assert search["home_exists"]
    home = env["HOME"]
    assert home != os.path.expanduser("~")
    assert {env[name] for name in example.CONFIG_ROOT_VARS} == {home}
    for name, value in example.KEY_SOURCE_SWITCHES.items():
        assert env[name] == value
    assert not os.path.exists(home)  # the temporary config home is removed afterwards
    assert PARENT_SECRET not in capsys.readouterr().out


@pytest.mark.asyncio
async def test_explicit_env_file_is_the_only_key_source(server, tmp_path):
    env_file = tmp_path / "webrouter.env"
    (result,) = await example.run("query", env_file=str(env_file), **server())
    env = _payload(result)["env"]
    assert env["WEB_ROUTER_ENV_FILE"] == str(env_file)
    assert env[PARENT_KEY] is None


@pytest.mark.asyncio
async def test_tool_error_is_raised(server):
    with pytest.raises(RuntimeError, match="fixture search failure"):
        await example.run("query", **server("tool-error"))


@pytest.mark.asyncio
async def test_missing_tool_fails(server):
    with pytest.raises(RuntimeError, match=example.EXTRACT_TOOL):
        await example.run("query", "https://example.org", **server("no-extract"))


@pytest.mark.asyncio
async def test_server_start_failure_surfaces(server):
    with pytest.raises(SageV2Error):
        await example.run("query", **server("crash"))


def test_server_env_carries_no_parent_keys(monkeypatch, tmp_path):
    monkeypatch.setenv(PARENT_KEY, PARENT_SECRET)
    plugin = example.create_plugin(str(tmp_path))
    (config,) = plugin.servers
    assert config.protocol == "stdio"
    assert config.command == example.DEFAULT_COMMAND
    assert PARENT_KEY not in config.env
    assert PARENT_SECRET not in config.model_dump_json()


def test_missing_command_names_the_install(monkeypatch):
    monkeypatch.setattr(example.shutil, "which", lambda command: None)
    with pytest.raises(RuntimeError, match="webrouter\\[mcp\\]"):
        example.resolve_command("web-router-mcp")
