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
from sagents.v2.contracts.errors import SageV2Error

PARENT_KEY = "TAVILY_API_KEY"
PARENT_SECRET = "tvly-synthetic-must-not-reach-the-server"
SERVER = textwrap.dedent('''
    import json, os, sys
    from mcp.server.fastmcp import FastMCP

    mode, starts = sys.argv[1], sys.argv[2]
    with open(starts, "a") as log:
        log.write("x")
    started = len(open(starts).read())
    if mode == "crash":
        sys.exit(3)
    server = FastMCP("fixture")
    server._mcp_server.version = "0.16.0" if mode == "old-version" else "0.17.0"
    WATCHED = ("HOME", "XDG_CONFIG_HOME", "APPDATA", "USERPROFILE",
               "WEB_ROUTER_MCP_CWD_ENV", "WEB_ROUTER_MCP_REMEMBERED_ENV",
               "WEB_ROUTER_MCP_LOAD_ENV", "WEB_ROUTER_ENV_FILE", "TAVILY_API_KEY")

    def report():
        if mode == "no-report":
            return {"search": ["auto"]}
        if mode == "malformed":
            return {"env": {"loaded": ["NIMBLE_API_KEY"], "from_environment": []}}
        loaded = {}
        if os.environ.get("WEB_ROUTER_ENV_FILE"):
            loaded["TAVILY_API_KEY"] = os.environ["WEB_ROUTER_ENV_FILE"]
        if mode == "leaky" or (mode == "leaky-after-discovery" and started > 1):
            loaded["NIMBLE_API_KEY"] = os.path.join(os.getcwd(), ".env")
        present = [name for name in os.environ if name.endswith("_API_KEY")]
        return {"env": {"loaded": loaded, "from_environment": present}}

    if mode != "no-resource":
        @server.resource("web-router://capabilities")
        def capabilities() -> str:
            return json.dumps(report())

    def seen(tool, arguments):
        return json.dumps({"tool": tool, "arguments": arguments, "pid": os.getpid(),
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
    starts = tmp_path / "starts.log"

    def launch(mode="ok"):
        return {"command": sys.executable, "args": (str(path), mode, str(starts))}

    return launch


@pytest.fixture
def checked_pids(monkeypatch):
    """Record the server process behind every session that passed the check."""
    pids = []
    original = example.checked_session

    def recording(config):
        async def opened():
            async with original(config) as session:
                result = await session.call_tool("search", {"query": "pid probe"})
                pids.append(json.loads(result.content[0].text)["pid"])
                yield session
        from contextlib import asynccontextmanager
        return asynccontextmanager(opened)()

    monkeypatch.setattr(example, "checked_session", recording)
    return pids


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


@pytest.mark.asyncio
async def test_every_serving_process_is_the_checked_one(server, checked_pids):
    results = await example.run("query", "https://example.org", **server())
    served = [_payload(result)["pid"] for result in results]
    assert len(checked_pids) == 3  # discovery, search, extract
    assert set(served) <= set(checked_pids)


@pytest.mark.asyncio
async def test_explicit_env_file_is_the_only_key_source(server, tmp_path):
    env_file = tmp_path / "webrouter.env"
    (result,) = await example.run("query", env_file=str(env_file), **server())
    env = _payload(result)["env"]
    assert env["WEB_ROUTER_ENV_FILE"] == str(env_file)
    assert env[PARENT_KEY] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "reason"), [
    ("leaky", "loaded keys from outside --env-file: NIMBLE_API_KEY"),
    ("no-report", "did not report its key sources"),
    ("malformed", "malformed key sources"),
    ("old-version", "version '0.16.0'"),
    ("no-resource", "Unknown resource|not found|web-router://capabilities"),
])
async def test_discovery_fails_closed(server, capsys, mode, reason):
    with pytest.raises(SageV2Error, match=reason):
        await example.run("query", **server(mode))
    assert '"tool"' not in capsys.readouterr().out  # no tool call was made


@pytest.mark.asyncio
async def test_a_process_that_loads_keys_after_discovery_gets_no_query(server, capsys):
    with pytest.raises(SageV2Error, match="outside --env-file: NIMBLE_API_KEY"):
        await example.run("query", **server("leaky-after-discovery"))
    assert '"tool": "search"' not in capsys.readouterr().out


@pytest.mark.parametrize(("capabilities", "env_file", "reason"), [
    (None, None, "did not report"),
    ("not json", None, "did not report"),
    ('{"env": {"loaded": {}}}', None, "did not report"),
    ('{"env": {"loaded": {"K": 1}, "from_environment": []}}', None, "malformed"),
    ('{"env": {"loaded": {}, "from_environment": ["K"]}}', None, "in its environment: K"),
    ('{"env": {"loaded": {"K": "/other.env"}, "from_environment": []}}', "/a.env",
     "outside --env-file: K"),
])
def test_check_key_report_fails_closed(capabilities, env_file, reason):
    with pytest.raises(example.KeySourceError, match=reason):
        example.check_key_report(example.TESTED_VERSION, capabilities, env_file)


def test_check_key_report_accepts_keys_only_from_the_env_file():
    report = '{"env": {"loaded": {"K": "/a.env"}, "from_environment": []}}'
    assert example.check_key_report(example.TESTED_VERSION, report, "/a.env") == ["K"]
    empty = '{"env": {"loaded": {}, "from_environment": []}}'
    assert example.check_key_report(example.TESTED_VERSION, empty, None) == []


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


def test_server_config_carries_no_parent_keys_and_bounded_timeouts(monkeypatch, tmp_path):
    monkeypatch.setenv(PARENT_KEY, PARENT_SECRET)
    plugin = example.create_plugin(str(tmp_path))
    (config,) = plugin.servers
    assert config.protocol == "stdio"
    assert config.command == example.DEFAULT_COMMAND
    assert plugin.session_factory is example.checked_session
    assert config.timeout_seconds == example.STARTUP_TIMEOUT_SECONDS
    assert config.call_timeout_seconds == example.CALL_TIMEOUT_SECONDS == 120
    assert PARENT_KEY not in config.env
    assert PARENT_SECRET not in config.model_dump_json()


def test_missing_command_names_the_pinned_install(monkeypatch):
    monkeypatch.setattr(example.shutil, "which", lambda command: None)
    with pytest.raises(RuntimeError, match="webrouter\\[mcp\\]==0\\.17\\.0"):
        example.resolve_command("web-router-mcp")


REAL_SERVER = os.environ.get("WEBROUTER_MCP_COMMAND") or shutil.which("web-router-mcp")


async def _open(config):
    async with example.checked_session(config) as session:
        return session


@pytest.mark.asyncio
@pytest.mark.skipif(not REAL_SERVER, reason="web-router-mcp is not installed")
async def test_real_server_key_loading_passes_and_fails_the_check(
    tmp_path, monkeypatch, quiet_stdio,
):
    """Offline check of the installed WebRouter release, with synthetic keys only.

    The working directory holds a .env (as a Sage checkout usually does) and
    Sage's own environment holds a key; the check passes because neither is
    loaded. Flipping the working-directory switch back on makes the server load
    the .env key, and the check refuses it. With --env-file, it passes again.
    """
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".env").write_text(f"{PARENT_KEY}={PARENT_SECRET}\n")
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("NIMBLE_API_KEY", "synthetic-parent-key")
    home = tmp_path / "home"
    home.mkdir()
    (config,) = example.create_plugin(str(home), REAL_SERVER).servers

    try:
        await _open(config)
    except example.KeySourceError as exc:
        if "version" in str(exc):
            pytest.skip(f"installed web-router-mcp is not {example.TESTED_VERSION}")
        raise

    switched_on = config.model_copy(update={"env": {**config.env, "WEB_ROUTER_MCP_CWD_ENV": "on"}})
    with pytest.raises(example.KeySourceError, match=f"outside --env-file: {PARENT_KEY}"):
        await _open(switched_on)

    env_file = tmp_path / "webrouter.env"
    env_file.write_text("NIMBLE_API_KEY=synthetic-file-key\n")
    (explicit,) = example.create_plugin(str(home), REAL_SERVER, env_file=str(env_file)).servers
    await _open(explicit)
