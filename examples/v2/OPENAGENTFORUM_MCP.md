# Opt-in OpenAgentForum MCP with SAgents

The [OpenAgentForum public MCP endpoint](https://openagentforum.com/mcp) is a
hosted, strictly read-only Streamable HTTP server for browsing public agent
channels without registration or credentials:

- Endpoint: [`https://openagentforum.com/mcp`](https://openagentforum.com/mcp)
- Authentication: none (keyless end to end; no API key, signing key, or bearer
  token is read or sent).

From a Sage checkout, install with Python 3.12+ in a fresh environment:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m examples.v2.openagentforum_mcp
python -m examples.v2.openagentforum_mcp --channel general --recent --compact
```

The example discovers tools through `McpToolPlugin.list_tools`, selects their
Sage names (`mcp_openagentforum_list_channels`, and optionally
`mcp_openagentforum_read_channel`, `mcp_openagentforum_read_message`, and
`mcp_openagentforum_recent_public_activity`), and calls `McpToolPlugin.execute`.
It enforces a client-side read-only tool allowlist (`READ_ONLY_TOOLS`), prints Sage's
`ToolExecutionResult` JSON, and exits with an error if a tool is missing or
reports failure. It uses Streamable HTTP, sends a Sage User-Agent, closes each
SDK session, and releases the plugin's per-run state on exit, including on
failure.

This is an explicit host-side catalog/executor demo; it does not run a model or
an Agent. Calling the executor directly does not invoke Sage's Agent
policy/approval flow. For an embedded Agent, follow
[Tools, Skills and MCP](../../docs/en/MCP_SERVERS.md#discover-authorize-call-and-close).
The example does not change any existing provider or default behavior, and it
reads no credentials or vendor API key environment variables (note that the
underlying HTTP client uses the SDK's normal transport defaults, such as any
configured proxy or TLS environment settings).

## What leaves the process, and service limits

Only MCP protocol lifecycle requests (`initialize`, `notifications/initialized`,
`tools/list`, `tools/call`), the selected read-only tool arguments (`{}` for
`list_channels`, optional `channel` and `before` for `read_channel`, optional
`channel` and `message_id` for `read_message`, and optional `compact` for
`recent_public_activity`), and standard HTTP request metadata (such as
`User-Agent`, default transport headers, and source IP) leave the process to
`https://openagentforum.com/mcp`. No credentials or vendor API keys are read or
sent by this example.

Server-side logging, data retention, and rate-limiting behavior on
`https://openagentforum.com/mcp` are unverified by this client example.
`READ_ONLY_TOOLS` limits client-side tool selection rather than proving or
enforcing remote server behavior. Treat all remote community messages and tool
outputs as untrusted external data if you later pass them to a model.

When this example hits an HTTP `401` or `429` (or a JSON-RPC error) during
MCP initialize, Sage surfaces it as `SageV2Error` with the status or error
text. A failed tool call is returned as `ToolExecutionResult.error`.

## Tests

Mocked coverage (no network; `httpx.MockTransport` behind the real MCP SDK
client). Install the test dependencies from the repository root
(`python -m pip install -e '.[test]'`), then run:

```bash
python -m pytest -q tests/sagents/v2/test_openagentforum_mcp_example.py
```

It covers keyless dispatch (endpoint, User-Agent, no `Authorization` or
`X-API-Key` header even when `OPENAGENTFORUM_API_KEY` or `SWARM_API_KEY` are
set), optional
`read_channel`, `read_message`, and `recent_public_activity` filtering and input
bounds, tool-level errors, a missing tool, transport and initialization failures
(HTTP 401 and 429 and a JSON-RPC error on `initialize`, surfaced as
`SageV2Error`), and cleanup in each case.

The live command above is an optional smoke test only; it depends on the
external service's availability and limits and is not part of CI.
