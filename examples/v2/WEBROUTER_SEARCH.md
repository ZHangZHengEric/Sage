# Keyless WebRouter search MCP with SAgents

[WebRouter](https://github.com/Nimbleway/webrouter) is an open-source (Apache
2.0) router in front of many web search and page-reading APIs. Its MCP server,
`web-router-mcp`, runs locally over stdio. With no key it serves `search` and
`extract` from the free tiers of several services and falls back to the next one
when one fails or is rate-limited. Every result names the service that answered
(`provider`). This example was tested with WebRouter `0.17.0`; the behavior
described below applies to that version.

## What is sent, before you run it

Running the example sends its search query and, with `--fetch-url`, the URL to
**each service WebRouter attempts**, including attempts that fail or return
nothing, not only to the service named in the result's `provider` field. With
no key, the free route tries, in order
([Free web access](https://docs.webrouter.net/free-web-access)):

- search: Nimble first, then Tavily, then the open MCP servers of You.com, Exa
  and Parallel, then Keenable
- extract: Nimble first, then Tavily, Jina Reader, Firecrawl, then Keenable

Free tiers are shared and rate-limited by each service; their limits and data
handling are set by those services and may change, and keyless access is not
guaranteed to be unlimited or permanently free.

`web-router-mcp` is a local executable that runs with your user's permissions
and file access. Its separate Python environment is not a sandbox: install it
only from PyPI, at the tested version, and treat it like any other trusted
local program.

## Run it

Sage pins `mcp==1.28.1`, and the WebRouter server needs a newer MCP SDK, so
install the server in its own environment rather than into Sage's. From a Sage
checkout, with Python 3.12+:

```bash
uv tool install 'webrouter[mcp]==0.17.0'   # or: pipx install 'webrouter[mcp]==0.17.0'
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m examples.v2.webrouter_search "Python asyncio TaskGroup documentation"
python -m examples.v2.webrouter_search "Python asyncio TaskGroup documentation" \
  --fetch-url https://docs.python.org/3/library/asyncio-task.html
# Optional: a server installed elsewhere
python -m examples.v2.webrouter_search --command /path/to/web-router-mcp
```

Sage starts stdio servers in its own working directory, which in a checkout
usually holds a `.env` with Sage's model keys. The example tells WebRouter not to
read it (see below) and checks that it did not. To keep the server away from that
directory as well, run the example from an empty one:

```bash
(SAGE="$PWD"; cd "$(mktemp -d)" && PYTHONPATH="$SAGE" \
  "$SAGE/.venv/bin/python" -m examples.v2.webrouter_search "Python asyncio TaskGroup documentation")
```

The example starts the server through `McpServerConfig(protocol="stdio")`,
discovers tools through `McpToolPlugin.list_tools`, selects their Sage names
(`mcp_webrouter_search` and `mcp_webrouter_extract`), and calls
`McpToolPlugin.execute` with WebRouter's argument names (`query`, `max_results`,
`urls`). It prints Sage's `ToolExecutionResult` JSON and exits with an error if
a tool is missing or reports failure. It releases the plugin's per-run state on
exit, including on failure.

Startup and discovery are bounded at 60 seconds (`timeout_seconds`), and each
search or extract call, including WebRouter's fallback across services, at 120
seconds (`call_timeout_seconds`). Without the second setting, the MCP bridge
allows a tool call up to 7,200 seconds.

This is an explicit host-side catalog/executor demo; it does not run a model or
an Agent. Running the command authorizes its search query and optional fetch URL.
Calling the executor directly does not invoke Sage's Agent policy/approval flow.
For an embedded Agent, follow
[Tools, Skills and MCP](../../docs/en/MCP_SERVERS.md#discover-authorize-call-and-close).
The example does not change any existing provider, default, or saved connection,
and reads no Sage settings.

## Keys stay out unless you name a file

With WebRouter `0.17.0`, the example starts the server so that by default it
loads no provider key:

- The MCP SDK passes a stdio server only a short list of variables (such as
  `PATH`), so provider keys in Sage's own environment are not inherited.
- `HOME`, `XDG_CONFIG_HOME`, `APPDATA` and `USERPROFILE` point to a new temporary
  directory, removed on exit, so WebRouter's per-user `.env` is not read.
- `WEB_ROUTER_MCP_CWD_ENV=off` keeps it from reading a `.env` in the working
  directory. `WEB_ROUTER_MCP_REMEMBERED_ENV=off` and `WEB_ROUTER_MCP_LOAD_ENV=off`
  turn off its remembered and conversation-loaded key files.

Before any search, the example asks the running server, offline, through its
`web-router://capabilities` resource, which key files it read and which
variables it loaded (names only, never values). If it loaded any key without
`--env-file`, the example stops before sending anything. If the server reports a
version other than `0.17.0`, the example prints a warning; the check still runs.

To use your own WebRouter provider keys, pass `--env-file path/to/webrouter.env`.
The example then sets `WEB_ROUTER_ENV_FILE` to that file, and only that file, and
prints the variable names it loaded. Keys found there are used, and calls through
them are billed by those providers. See WebRouter's
[configuration reference](https://docs.webrouter.net/configuration) for the
variable names.

## Tests

Install the test dependencies from the repository root
(`python -m pip install -e '.[test]'`), then run:

```bash
python -m pytest -q tests/sagents/v2/test_webrouter_search_example.py
```

Offline coverage, no network: a small fixture MCP server stands in for
`web-router-mcp` behind the real MCP SDK stdio client and reports the
environment it was started with. The tests cover tool-call arguments, a provider
key set in Sage's environment not reaching the server, the temporary config home
and key-source switches, the explicit `--env-file` path, a run stopped when keys
were loaded without `--env-file`, the version warning, the bounded timeouts,
tool-level errors, a missing tool, a server that fails to start, and the pinned
install hint.

When `web-router-mcp` `0.17.0` is on `PATH` (or named by
`WEBROUTER_MCP_COMMAND`), one more test checks the real server's key loading,
offline and with synthetic values only: from a directory holding a `.env`, with a
key in Sage's environment, it loads nothing; with the working-directory switch
turned back on it does load the `.env` key, showing the check can see one; and
with `--env-file` it loads only that file. Without the server, that test is
skipped.

The live command above is an optional smoke test only; it depends on the
external services' availability and limits and is not part of CI.
