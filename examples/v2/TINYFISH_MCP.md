# Opt-in TinyFish MCP search and fetch with SAgents

[TinyFish's MCP server](https://docs.tinyfish.ai/mcp-integration) is a hosted
Streamable HTTP server at `https://agent.tinyfish.ai/mcp`. This example shows
what the other search examples do not: how a search hit becomes a fetch result,
and what the script does when the search is empty or the fetch fails.

It needs a TinyFish account and API key (create one on the
[API Keys page](https://agent.tinyfish.ai/api-keys)); there is no keyless path
in this example. The key is read from `TINYFISH_API_KEY`, held as a `SecretStr`
and sent only in the `X-API-Key` header, as described under
[Authentication](https://docs.tinyfish.ai/mcp-integration#authentication).
Usage limits and charges are on https://docs.tinyfish.ai.

From a Sage checkout, install with Python 3.12+ in a fresh environment:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
TINYFISH_API_KEY=... python -m examples.v2.tinyfish_mcp
```

## What the example does

It is a fixed, read-only demo on public data. There are no command-line
arguments, no model and no Agent, so nothing chooses among the server's tools:

1. Discover tools with `McpToolPlugin.list_tools` and require the two it uses,
   `mcp_tinyfish_search` and `mcp_tinyfish_fetch_content`. The server also lists
   TinyFish's web agent, browser-session and other account tools; the example
   never calls them.
2. Call `search` with the fixed query `Python asyncio TaskGroup documentation`
   and `include_domains: "docs.python.org"`.
3. If the search has no results, print `search: no results, so nothing is
   fetched` and exit 0 without calling `fetch_content`. `include_domains` is
   only a hint to the search, so the example then takes the first result whose
   URL uses `https` on exactly the host `docs.python.org`, with no user info and
   no other port. If no result qualifies, print `search: no result on
   https://docs.python.org, so nothing is fetched` and exit 0 without a fetch.
4. Call `fetch_content` with `{"urls": [<that url>], "format": "markdown"}` and
   print the page title, the URL, the text length and the first 500 characters.

Failures exit with a message and a non-zero status, and the plugin's per-run
state is released and the SDK session closed in every case:

- `search` or `fetch_content` returns an MCP tool error: `<tool> failed: <text>`;
  a failed search never reaches `fetch_content`.
- `fetch_content` reports the URL in its `errors` list: `fetch_content could not
  read <url>`, with the URL the example sent and none of the provider's text. An
  empty result, a page whose `text` is missing, blank or not a string, or a reply
  that is not a JSON object also stops the run.
- A reply whose `results` or `errors` is not a list of objects stops the run with
  one fixed message, `TinyFish returned a reply in an unexpected shape`, and
  prints none of the reply.
- A missing tool stops the run before any tool call.
- An HTTP error during MCP initialize surfaces as `SageV2Error` with the status;
  the script adds "Check TINYFISH_API_KEY." for `401`, "Check the TinyFish
  account." for `402` and "Retry later." for `429`.
- Without `TINYFISH_API_KEY` it exits before opening any connection.

Calling the executor directly does not invoke Sage's Agent policy/approval flow.
For an embedded Agent, follow
[Tools, Skills and MCP](../../docs/en/MCP_SERVERS.md#discover-authorize-call-and-close).
The example does not change any existing provider, default search behavior,
fallback, dependency or workflow, and it reads no settings other than
`TINYFISH_API_KEY`.

## What leaves the machine

Sent to TinyFish's hosted MCP service at `agent.tinyfish.ai`:

- the API key, in `X-API-Key`;
- the fixed search query and the `docs.python.org` domain filter;
- the URL of the first search result, for `fetch_content`;
- the client name `sage` (an `X-TF-Client-Name: sage` header and MCP
  `clientInfo.name`), a Sage User-Agent, and the request metadata a normal HTTP
  client sends (for example the source IP).

TinyFish then reads that public page from its own servers. See TinyFish's
[privacy policy](https://www.tinyfish.ai/privacy-policy) for how the service
handles data, and the [MCP tools reference](https://docs.tinyfish.ai/mcp-integration/tools)
for the full `search` and `fetch_content` options.

## Tests

Mocked coverage (no network; `httpx.MockTransport` behind the real MCP SDK client).
Install the test dependencies from the repository root (`python -m pip install -e '.[test]'`), then run:

```bash
python -m pytest -q tests/sagents/v2/test_tinyfish_mcp_example.py
```

It covers the search-to-fetch hand-off (endpoint, `X-API-Key`, `X-TF-Client-Name`
and `clientInfo.name`, no `Authorization` header, the exact arguments of both
calls, and that only `search` and `fetch_content` are called although the
fixture also lists agent and browser tools), no fetch on empty results, the
fetch-target check (out-of-scope HTTPS hits before a valid one, so only the valid
URL is sent; no valid hit, so no fetch; `http://docs.python.org`,
`docs.python.org.example.com`, a sibling host, user info, another port and a URL
that does not parse), a search tool error, the fetch failure paths (tool error,
per-URL error, empty result, non-JSON reply, and page text that is missing,
blank or not a string), malformed `results` and `errors` entries with one fixed
message and no provider data printed, a missing tool, the missing-key exit with
no request, HTTP `401`, `402` and `429` on initialize, and cleanup in each case.

The key checks are scoped to these fixtures: their responses never contain the
key, so the tests show the example itself does not print the key or add it to
the raised error, its repr or the config repr. `SecretStr` protects configuration
serialization only. It does not redact text a provider returns.

The live command above is an optional smoke test only; it depends on the
external service and a TinyFish account and is not part of CI.
