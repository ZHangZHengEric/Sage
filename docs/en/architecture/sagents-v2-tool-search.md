---
layout: default
title: On-demand tool discovery
parent: Architecture
nav_order: 23
lang: en
ref: v2-detail-sagents-v2-tool-search
---

{% include lang_switcher.html %}

# On-demand tool discovery

`sage.tool-selection.search` is optional. The primary model calls `tool_search`; the next request carries complete schemas for matching tools, without an auxiliary selector or `tool_expand_tools`. The default remains `llm`.

## Limits and scope

| Field | Owner | Meaning |
| --- | --- | --- |
| `max_direct_tools` | Selection config | Direct tool limit; default 24, range 0–10000 |
| `tools` | AgentDefinition | Complete authorized search scope |
| `direct_tools` | AgentDefinition | Explicit direct subset of tools; SDK default empty |
| `tool_search` | Runtime | Automatically composed; excluded from the direct quota |

A zero limit requires an empty direct list. An explicit direct choice overrides a provider's default deferred-loading hint, while authorization, invocation mode and model input filters still apply.

```python
from sagents.v2.package.manifest.agents import AgentDefinition
from sagents.v2.package.manifest.runtime import CapabilitySelection

selection = CapabilitySelection(
    plugin="sage.tool-selection.search",
    config={"max_direct_tools": 24},
)
agent = AgentDefinition(
    name="Assistant",
    instructions={"inline": "Use the available tools."},
    tools=("file_read", "file_write"),
    direct_tools=("file_read",),
)
```

Bind `selection` to `runtime.capabilities["tool.selection-policy"]`. Configure the limit on strategy pages and select direct tools within the Agent's tool scope. MCP tools share that scope with ordinary tools.

## Search and context

An exact tool name returns only that tool, even when it is already visible. Keyword searches rank matches missing from the current model request first. Visible matches fill any remaining slots. Each group is ordered by descending BM25 score, with ties broken by tool name.

Search accepts a nonempty query up to 1024 characters and a limit from 1–16, default 8. Results contain names and short descriptions; full schemas are supplied through the next request's tools. Visibility follows paired successful search results in the actual model context and disappears when those results leave the window or are summarized. It is not a permanent Run-wide activation set.

## SDK integration

`create_loop` uses the compiled Agent's direct list and authorized catalog. Lower-level `create_engine` and `AgentLoopEngine` accept `direct_tools`; custom builders pass that list through `ToolSelectionRequest` and call `select_for_context` after preparing messages. Direct hosts may compose `ToolDiscoveryProvider` with the existing composite catalog/executor and must enforce catalog authorization.

Recovery uses canonical result Items and existing checkpoints. The local index is lazy, invalidated by catalog changes and released with the Run. Existing llm/direct/recent/lexical selection and expansion behavior is unchanged.

## Deferred schemas with other selection policies

With `direct`, `recent`, `lexical` or `llm`, mark a tool with `@tool(defer_loading=True)` or `definition.with_deferred_loading()` and include `tool_expand_tools` in the run. The model initially sees the tool name and a short description. It can request the full schema with `tool_expand_tools`.

A valid direct call still goes through the usual policy and execution checks. If argument validation fails before expansion, the runtime preserves the error and requests the schema for the next step within the run's tool limits. The model can correct the call. Recovery restores the expansion without replaying settled calls. The `search` policy continues to use its own discovery results.
