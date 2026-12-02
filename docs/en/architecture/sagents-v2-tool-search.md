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

Select `sage.tool-selection.search` through `tool.selection-policy` to enable the ordinary function tool `tool_search`. The primary model requests discovery when needed; local BM25 returns matches and the next model request supplies their complete schemas. No auxiliary selection model or `tool_expand_tools` call is required.

## Configuration

```python
from sagents.v2.package.manifest.runtime import CapabilitySelection

selection = CapabilitySelection(
    plugin="sage.tool-selection.search",
    config={"direct_tools": ["turn_status", "load_skill"]},
)
# Bind selection to runtime.capabilities["tool.selection-policy"].
```

`direct_tools` lists authorized tools to show upfront and defaults to an empty list. The discovery entry is composed by the SDK. Explicit deferred-loading hints still require discovery. Configuration never grants access to business tools.

## Search and visibility

`tool_search(query, limit=8)` accepts a non-empty query of at most 1,024 characters and a limit between 1 and 16. Result content contains names and short descriptions; schemas are supplied through the next request's `tools` field.

Visibility derives from successful, paired search results in the final model context for the current Run. Once history windowing or summarization removes those results, their schemas are no longer injected. Committed result metadata provides recovery; there is no permanent loaded-tool set or new checkpoint field.

The index is built lazily, invalidated by catalog changes and released at Run completion. The original Provider catalog remains in host memory. Current authorization, invocation mode and model-input filters apply to discovery and subsequent requests.

## SDK integration

`AgentCompositionFactory.create_loop` and `create_engine` compose discovery only for the selected search policy. Direct `create_engine` callers must provide an authorized catalog. Hosts that construct `AgentLoopEngine` themselves can compose `ToolDiscoveryProvider(policy, catalog_reader)` with the existing composite catalog and executor; custom request builders call `select_for_context` after context assembly.

Existing selection policies, default configuration and expansion behavior remain unchanged. The search policy does not expose the legacy expansion entry.
