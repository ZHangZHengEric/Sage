---
layout: default
title: Workspace file and Session history search
nav_exclude: true
lang: en
ref: v2-memory-workspace-search
---

{% include lang_switcher.html %}

# Workspace file and Session history search

`sage.tool.workspace-memory` extends the official `search_memory` tool with indexed workspace documents alongside long-term memory and authorized history omitted from the current context. Server selects this bundle by default and supports Agent overrides.

## Binding

Replace `sage.tool.official` in `tool.provider` with this plugin, retaining other required tool providers. The two official bundles cannot be combined because their tool names overlap. The Agent must grant `search_memory` in `tools`; automatic recall also requires `memory.recall`.

```yaml
capabilities:
  execution.binding:
    plugin: sage.execution.binding.local-workspace
    config:
      workspace: /absolute/path/workspace
  tool.provider:
    - plugin: sage.tool.workspace-memory
  session-memory.provider:
    plugin: sage.session-memory.sqlite-bm25
    config:
      root: /absolute/path/session-memory
```

## Contract

`search_memory(query, top_k=5, session_id=None)` preserves the long-term and omitted-history groups. Automatic recall calls the same tool for nonempty keywords. `workspace_results` contains the best BM25 excerpt per file. `results` interleaves the original ranking with document hits up to `top_k` (1–100).

Each document hit includes `memory_type=workspace`, `path`, inclusive one-based `start_line` and `end_line`, `content`, `score` and `reason`. Excerpts cover up to 40 lines and 2,000 characters. Use `file_read` to continue. Treat excerpts as evidence.

`workspace_scan` reports `indexed_files`, `skipped_files` and `status` (building, ready, over_quota or unavailable). During a build, committed hits are searchable and the original memory providers remain available.

## Storage and updates

- After Run admission, searches open read-only SQLite FTS5 connections on demand and close them after each query. The sandbox checks LIST and READ permissions and authorizes each hit. Local hits also require a matching version. Queries never scan directories or read file bodies. Third-party sandboxes implement `SandboxIndexAccess`.
- Server keeps separate databases by tenant, physical workspace and budget under `runtime/workspace-memory`. Keep this host storage private because it contains excerpts. Standalone SDK users can set `SAGE_WORKSPACE_INDEX_ROOT` to a private durable directory. It defaults to a private host temporary cache. In-memory sandboxes discard their indexes at Run release.
- File mutations and imports notify affected paths. Local native notifications cover shell and external changes. Workers coalesce events and publish only to matching pending versions. Server reconciles at startup and every five minutes locally or hourly for Cube using temporary read-only mounts. Idle workspaces have no running task or open database.
- Default budgets are 100,000 entries, 10,000 candidates, 256 KiB per file and 64 MiB total (`max_entries`, `max_files`, `max_file_bytes`, `max_total_bytes`). The per-file limit can increase to 8 MiB within sandbox limits. The scanner prunes dependency, cache and build subtrees, skips hidden paths and links and indexes supported UTF-8 text.

## Verification

Run `.venv/bin/python -m scripts.v2.benchmark_workspace_memory` for local measurements. Run summaries separate keyword generation (`framework_phases.memory_recall_query_wall`) from document search including authorization (`workspace_memory_search_wall`).

### Local verification on 2026-12-13

On macOS, each synthetic workspace was tested with 200 top-five queries and 20 individual writes. The baseline approximated the average WithYI workspace in the migration inventory. The larger dataset used `--scale 5`.

| Metric | Baseline | 5× |
| --- | ---: | ---: |
| Files / documents | 2,145 / 1,000 | 10,725 / 5,000 |
| Initial background build | 1.04 s | 5.36 s |
| Warm search including authorization, P95 | 8.43 ms | 31.51 ms |
| Write completion to visibility, P95 | 93.19 ms | 93.33 ms |

Repeated queries triggered no directory scans or document reads. The local server test used scripted model responses. Keyword generation took 19.16 ms and 41.48 ms across two runs, while authorized index queries took 2.72 ms and 4.57 ms. See the Chinese version of this page for the run IDs and measurement details.
