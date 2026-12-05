"""Exercise the WebRouter example through the real Sage bridge and MCP SDK stdio transport.

A small fixture MCP server stands in for ``web-router-mcp`` and reports the
environment it was started with; no live network calls. When the tested
WebRouter release is installed, an extra offline test checks how that real
server loads keys, using synthetic values only.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import textwrap

import mcp.client.stdio as mcp_stdio
import pytest

from examples.v2 import webrouter_search as example

PARENT_KEY = "TAVILY_API_KEY"
PARENT_SECRET = "tvly-synthetic-must-not-reach-the-server"
SERVER = textwrap.dedent('''
    import json, os, sys
    from mcp.server.fastmcp import FastMCP

    mode = sys.argv[1]
    if mode == "crash":
        sys.exit(3)
    server = FastMCP("fixture")
    server._mcp_server.version = "0.16.0" if mode == "old-version" else "0.17.0"
    WATCHED = ("HOME", "XDG_CONFIG_HOME", "APPDATA", "USERPROFILE",
               "WEB_ROUTER_MCP_CWD_ENV", "WEB_ROUTER_MCP_REMEMBERED_ENV",
               "WEB_ROUTER_MCP_LOAD_ENV", "WEB_ROUTER_ENV_FILE", "TAVILY_API_KEY")

    @server.resource("web-router://capabilities")
    def capabilities() -> str:
        loaded = {}
        if os.environ.get("WEB_ROUTER_ENV_FILE"):
            loaded["TAVILY_API_KEY"] = os.environ["WEB_ROUTER_ENV_FILE"]
        if mode == "leaky":
            loaded["NIMBLE_API_KEY"] = os.path.join(os.getcwd(), ".env")
        present = [name for name in os.environ if name.endswith("_API_KEY")]
        return json.dumps({"env": {"loaded": loaded, "from_environment": present}})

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
def quiet_stdio(tmp_path, monkeypatch):
    """The SDK sends a server's stderr to sys.stderr, which has no file
    descriptor under pytest's capture; give it a real file instead."""
    errlog = (tmp_path / "server.err").open("w")
    original = mcp_stdio.stdio_client
    monkeypatch.setattr(
        mcp_stdio, "stdio_client",
        lambda parameters, errlog_=errlog: original(parameters, errlog=errlog_),
    )
    yield
    errlog.close()


@pytest.fixture
def server(tmp_path, monkeypatch, quiet_stdio):
    monkeypatch.setenv(PARENT_KEY, PARENT_SECRET)
    path = tmp_path / "fixture_server.py"
    path.write_text(SERVER)

    def launch(mode="ok"):
        return {"command": sys.executable, "args": (str(path), mode)}

    return launch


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
    captured = capsys.readouterr()
    assert PARENT_SECRET not in captured.out + captured.err
    assert "warning" not in captured.err


@pytest.mark.asyncio
async def test_explicit_env_file_is_the_only_key_source(server, tmp_path, capsys):
    env_file = tmp_path / "webrouter.env"
    (result,) = await example.run("query", env_file=str(env_file), **server())
    env = _payload(result)["env"]
    assert env["WEB_ROUTER_ENV_FILE"] == str(env_file)
    assert env[PARENT_KEY] is None
    assert f"Using keys from --env-file: {PARENT_KEY}" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_keys_loaded_without_env_file_stop_the_run(server, capsys):
    with pytest.raises(RuntimeError, match="NIMBLE_API_KEY"):
        await example.run("query", **server("leaky"))
    assert '"tool"' not in capsys.readouterr().out  # no search was sent


@pytest.mark.asyncio
async def test_untested_server_version_warns(server, capsys):
    await example.run("query", **server("old-version"))
    assert "0.16.0 is not the tested version 0.17.0" in capsys.readouterr().err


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
    with pytest.raises(RuntimeError, match="could not start or query"):
        await example.run("query", **server("crash"))


def test_server_config_carries_no_parent_keys_and_bounded_timeouts(monkeypatch, tmp_path):
    monkeypatch.setenv(PARENT_KEY, PARENT_SECRET)
    plugin = example.create_plugin(str(tmp_path))
    (config,) = plugin.servers
    assert config.protocol == "stdio"
    assert config.command == example.DEFAULT_COMMAND
    assert config.timeout_seconds == example.STARTUP_TIMEOUT_SECONDS
    assert config.call_timeout_seconds == example.CALL_TIMEOUT_SECONDS == 120
    assert PARENT_KEY not in config.env
    assert PARENT_SECRET not in config.model_dump_json()


def test_missing_command_names_the_pinned_install(monkeypatch):
    monkeypatch.setattr(example.shutil, "which", lambda command: None)
    with pytest.raises(RuntimeError, match="webrouter\\[mcp\\]==0\\.17\\.0"):
        example.resolve_command("web-router-mcp")


REAL_SERVER = os.environ.get("WEBROUTER_MCP_COMMAND") or shutil.which("web-router-mcp")


@pytest.mark.asyncio
@pytest.mark.skipif(not REAL_SERVER, reason="web-router-mcp is not installed")
async def test_real_server_ignores_keys_in_the_working_directory(
    tmp_path, monkeypatch, quiet_stdio,
):
    """Offline check of the installed WebRouter release, with synthetic keys only.

    The working directory holds a .env (as a Sage checkout usually does) and
    Sage's own environment holds a key; neither may be loaded. Flipping the
    working-directory switch back on shows the check can see a loaded key.
    """
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".env").write_text(f"{PARENT_KEY}={PARENT_SECRET}\n")
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("NIMBLE_API_KEY", "synthetic-parent-key")
    home = tmp_path / "home"
    home.mkdir()
    (config,) = example.create_plugin(str(home), REAL_SERVER).servers

    version, report = await example.key_report(config)
    if version != example.TESTED_VERSION:
        pytest.skip(f"installed web-router-mcp is {version}, not {example.TESTED_VERSION}")
    assert example.loaded_keys(report) == []
    (cwd_source,) = [s for s in report["searched"] if s["source"] == "working directory"]
    assert cwd_source["status"] == "skipped"

    switched_on = config.model_copy(update={"env": {**config.env, "WEB_ROUTER_MCP_CWD_ENV": "on"}})
    _, control = await example.key_report(switched_on)
    assert example.loaded_keys(control) == [PARENT_KEY]

    env_file = tmp_path / "webrouter.env"
    env_file.write_text("NIMBLE_API_KEY=synthetic-file-key\n")
    (explicit,) = example.create_plugin(str(home), REAL_SERVER, env_file=str(env_file)).servers
    _, from_file = await example.key_report(explicit)
    assert example.loaded_keys(from_file) == ["NIMBLE_API_KEY"]
    assert set(from_file["loaded"].values()) == {str(env_file)}
