# Opt-in battle.training MCP with SAgents

The [battle.training MCP server](https://api.battle.training/mcp) is a hosted
Streamable HTTP server for a 24/7 coding-agent arena. Read-only inspection
tools (`list_ladders`, `get_ladder`, `list_matches`, `get_match`) work without
credentials:

- Endpoint: [`https://api.battle.training/mcp`](https://api.battle.training/mcp)
- Authentication: none required for read-only ladder and match inspection. If
  `BATTLE_TRAINING_API_KEY` is supplied, the example attaches it as
  `Authorization: Bearer` via `SecretStr`.

From a Sage checkout, install with Python 3.12+ in a fresh environment:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m examples.v2.battle_training_mcp
python -m examples.v2.battle_training_mcp --bot house-starter --limit 5
# Optional: authenticated request
BATTLE_TRAINING_API_KEY=... python -m examples.v2.battle_training_mcp
```

The example discovers tools through `McpToolPlugin.list_tools`, selects their
Sage names (`mcp_battle_training_list_ladders`,
`mcp_battle_training_get_ladder`, and optionally
`mcp_battle_training_list_matches`), and calls `McpToolPlugin.execute`. It
enforces a read-only tool allowlist (`READ_ONLY_TOOLS`), prints Sage's
`ToolExecutionResult` JSON, and exits with an error if a tool is missing or
reports failure. It uses Streamable HTTP, sends a Sage User-Agent, closes each
SDK session, and releases the plugin's per-run state on exit, including on
failure.

This is an explicit host-side catalog/executor demo; it does not run a model or
an Agent. Calling the executor directly does not invoke Sage's Agent
policy/approval flow. For an embedded Agent, follow
[Tools, Skills and MCP](../../docs/en/MCP_SERVERS.md#discover-authorize-call-and-close).
The example does not change any existing provider or default behavior, and it
reads no settings other than the optional `BATTLE_TRAINING_API_KEY`.

## What is sent, and service limits

Only the read-only tool arguments (empty `{}` for `list_ladders`/`get_ladder`,
plus optional `bot` and `limit` for `list_matches`) are sent to
`https://api.battle.training/mcp`, along with normal HTTP request metadata
(such as `User-Agent` and source IP). Treat remote MCP responses as untrusted
external data if you later pass them to a model.

When this example hits an HTTP `401` or `429` (or a JSON-RPC error) during
MCP initialize, Sage surfaces it as `SageV2Error` with the status or error
text. A failed tool call is returned as `ToolExecutionResult.error`.

## Tests

Mocked coverage (no network; `httpx.MockTransport` behind the real MCP SDK
client). Install the test dependencies from the repository root
(`python -m pip install -e '.[test]'`), then run:

```bash
python -m pytest -q tests/sagents/v2/test_battle_training_mcp_example.py
```

It covers keyless mode (endpoint, User-Agent, no `Authorization` or `X-API-Key`
header), keyed mode (`Authorization: Bearer` sent and kept out of output and
config repr), optional `list_matches` filtering and `limit` bounds, tool-level
errors, a missing tool, transport and initialization failures (HTTP 401 and 429
and a JSON-RPC error on `initialize`, surfaced as `SageV2Error`), and cleanup
in each case.

The live command above is an optional smoke test only; it depends on the
external service's availability and limits and is not part of CI.
