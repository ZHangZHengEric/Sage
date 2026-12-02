# Opt-in You.com MCP with SAgents

The [You.com MCP server](https://you.com/docs/agents/mcp-server) is a hosted
Streamable HTTP server. Official endpoints:

- Keyless: [`https://api.you.com/mcp/free`](https://api.you.com/mcp/free)
  exposes `you-search`, `you-extract`, and `you-discover`, with a limit of 100
  queries per day. A `?profile=` parameter on this path is ignored. Official
  docs also describe the authenticated server at
  [`https://api.you.com/mcp`](https://api.you.com/mcp).
- Authenticated: `https://api.you.com/mcp` with an API key
  (`Authorization: Bearer`, from `YDC_API_KEY`) or OAuth 2.1, as documented in
  the [MCP server guide](https://you.com/docs/agents/mcp-server). That
  connection can list additional tools (`you-contents`, `you-research`,
  `you-finance`, `you-balance`) subject to the key's scopes and any tool
  allowlist.

Keyless `you-extract` may pass only `url`. Without a key, fields such as
`formats`, `extraction_source`, `timeout`, and `parse_effort` are dropped
before the Extract API is called, and upstream defaults apply. Those fields
are documented for API-key use in the same official guide.

From a Sage checkout, install with Python 3.12+ in a fresh environment:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m examples.v2.youcom_mcp "Python asyncio TaskGroup documentation"
python -m examples.v2.youcom_mcp "Python asyncio TaskGroup documentation" \
  --fetch-url https://docs.python.org/3/library/asyncio-task.html
# Optional: authenticated /mcp
YDC_API_KEY=... python -m examples.v2.youcom_mcp "Python asyncio TaskGroup documentation"
```

The example discovers tools through `McpToolPlugin.list_tools`, selects their
Sage names (`mcp_youcom_you_search` and `mcp_youcom_you_extract`), and calls
`McpToolPlugin.execute` with You.com's argument names (`query`, `url`). It
prints Sage's `ToolExecutionResult` JSON and exits with an error if a tool is
missing or reports failure. It uses Streamable HTTP, sends a Sage User-Agent,
closes each SDK session, and releases the plugin's per-run state on exit,
including on failure.

This is an explicit host-side catalog/executor demo; it does not run a model or
an Agent. Running the command authorizes its search query and optional extract
URL. Calling the executor directly does not invoke Sage's Agent policy/approval
flow. For an embedded Agent, follow
[Tools, Skills and MCP](../../docs/en/MCP_SERVERS.md#discover-authorize-call-and-close).
The example does not change any existing provider, default search behavior, or
fallback, and it reads no settings other than the optional `YDC_API_KEY`.

## What is sent, and service limits

The search query and, with `--fetch-url`, the page URL are sent to You.com's
hosted MCP service, along with the request metadata a normal HTTP client
sends (for example User-Agent and source IP). This example does not claim
zero data retention for keyless use. See You.com's
[privacy policy](https://you.com/privacy) for how the service handles data.

The free MCP profile is limited to 100 queries per day, as documented in the
[MCP server guide](https://you.com/docs/agents/mcp-server) and
[authentication](https://you.com/docs/using-the-api/authentication) pages.
Authenticated API rate limits and the `429 Too Many Requests` response (with
optional `X-RateLimit-*` or `Retry-After` headers) are documented on the
[rate limits](https://you.com/docs/using-the-api/rate-limits) page. A key
without the required product scope returns `403 Forbidden` with
`{"detail": "Missing required scopes"}`, per the
[authentication](https://you.com/docs/using-the-api/authentication#scopes-and-403-responses)
docs. The MCP guide's troubleshooting section also describes authentication
errors such as "Invalid API key" and a `401` after a completed OAuth flow.

When this example hits an HTTP `401` or `429` (or a JSON-RPC error) during
MCP initialize, Sage surfaces it as `SageV2Error` with the status or error
text. A failed tool call is returned as `ToolExecutionResult.error`.

## Tests

Mocked coverage (no network; `httpx.MockTransport` behind the real MCP SDK client).
Install the test dependencies from the repository root (`python -m pip install -e '.[test]'`), then run:

```bash
python -m pytest -q tests/sagents/v2/test_youcom_mcp_example.py
```

It covers free mode (endpoint, User-Agent, no `Authorization` or `X-API-Key`
header), keyed mode (`Authorization: Bearer` sent), tool-call arguments
(extract sends only `url`), tool-level errors, a missing tool, transport and
initialization failures (HTTP 401 and 429 and a JSON-RPC error on
`initialize`, surfaced as `SageV2Error`), and cleanup in each case.

The key checks are scoped to these fixtures: their responses never contain the
key, so the tests show the example itself does not print the key or add it to
the raised error or the config repr. `SecretStr` protects configuration
serialization only. It does not redact text a provider returns or what chained
exceptions carry.

The live command above is an optional smoke test only; it depends on the
external service's availability and limits and is not part of CI.
