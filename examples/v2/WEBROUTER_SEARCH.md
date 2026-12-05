# Keyless WebRouter search MCP with SAgents

[WebRouter](https://github.com/Nimbleway/webrouter) is an open-source (Apache
2.0) router in front of many web search and page-reading APIs. Its MCP server,
`web-router-mcp`, runs locally over stdio. With no key it serves `search` and
`extract` from the free tiers of several services and falls back to the next one
when one fails or is rate-limited, so the example keeps working when a single
free tier is unavailable. Every result names the service that answered
(`provider`). See [Free web access](https://docs.webrouter.net/free-web-access)
for the services and the order they are tried in.

Sage pins `mcp==1.28.1`, and the WebRouter server needs a newer MCP SDK, so
install the server in its own environment rather than into Sage's. From a Sage
checkout, with Python 3.12+:

```bash
uv tool install 'webrouter[mcp]>=0.17'   # or: pipx install 'webrouter[mcp]>=0.17'
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m examples.v2.webrouter_search "Python asyncio TaskGroup documentation"
python -m examples.v2.webrouter_search "Python asyncio TaskGroup documentation" \
  --fetch-url https://docs.python.org/3/library/asyncio-task.html
# Optional: a server installed elsewhere
python -m examples.v2.webrouter_search --command /path/to/web-router-mcp
```

The example starts the server through `McpServerConfig(protocol="stdio")`,
discovers tools through `McpToolPlugin.list_tools`, selects their Sage names
(`mcp_webrouter_search` and `mcp_webrouter_extract`), and calls
`McpToolPlugin.execute` with WebRouter's argument names (`query`, `max_results`,
`urls`). It prints Sage's `ToolExecutionResult` JSON and exits with an error if
a tool is missing or reports failure. It releases the plugin's per-run state on
exit, including on failure.

This is an explicit host-side catalog/executor demo; it does not run a model or
an Agent. Running the command authorizes its search query and optional fetch URL.
Calling the executor directly does not invoke Sage's Agent policy/approval flow.
For an embedded Agent, follow
[Tools, Skills and MCP](../../docs/en/MCP_SERVERS.md#discover-authorize-call-and-close).
The example does not change any existing provider, default, or saved connection,
and reads no Sage settings.

## Keys stay out unless you name a file

The server can read provider keys from several places. The example starts it so
that, by default, it uses none:

- The MCP SDK passes a stdio server only a short list of variables (such as
  `PATH`), so provider keys in Sage's own environment are not inherited.
- `HOME`, `XDG_CONFIG_HOME`, `APPDATA` and `USERPROFILE` point to a new temporary
  directory, removed on exit, so WebRouter's per-user `.env` is not read.
- `WEB_ROUTER_MCP_CWD_ENV=off` keeps it from reading a `.env` in the working
  directory, which in a Sage checkout usually holds Sage's model keys.
  `WEB_ROUTER_MCP_REMEMBERED_ENV=off` and `WEB_ROUTER_MCP_LOAD_ENV=off` turn off
  its remembered and conversation-loaded key files.

To use your own WebRouter provider keys, pass `--env-file path/to/webrouter.env`.
The example then sets `WEB_ROUTER_ENV_FILE` to that file, and only that file.
Keys found there are used, and calls through them are billed by those providers.
See WebRouter's [configuration reference](https://docs.webrouter.net/configuration)
for the variable names.

## What is sent, and service limits

The search query and, with `--fetch-url`, the URL are sent to the service that
answers, named in each result's `provider` field. With no key that is one of the
free tiers listed on [Free web access](https://docs.webrouter.net/free-web-access)
(for search: Nimble, Tavily, then the open MCP servers of You.com, Exa and
Parallel, then Keenable). Free tiers are shared and rate-limited by each service;
their limits and data handling are set by those services and may change, and
keyless access is not guaranteed to be unlimited or permanently free. WebRouter
itself runs on your machine and sends each key only to its own provider.

## Tests

Offline coverage, no network: a small fixture MCP server stands in for
`web-router-mcp` behind the real MCP SDK stdio client and reports the
environment it was started with. Install the test dependencies from the
repository root (`python -m pip install -e '.[test]'`), then run:

```bash
python -m pytest -q tests/sagents/v2/test_webrouter_search_example.py
```

It covers tool-call arguments, a provider key set in Sage's environment not
reaching the server, the temporary config home and key-source switches, the
explicit `--env-file` path, tool-level errors, a missing tool, a server that
fails to start (surfaced as `SageV2Error`), and the install hint when the server
command is not found.

The live command above is an optional smoke test only; it depends on the
external services' availability and limits and is not part of CI.
