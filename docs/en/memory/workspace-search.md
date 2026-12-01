---
layout: default
title: Workspace file and Session history search
nav_exclude: true
lang: en
ref: v2-memory-workspace-search
---

{% include lang_switcher.html %}

# Workspace file and Session history search

`sage.tool.workspace-memory` is an optional Run-scoped tool plugin. It supplies the official tool bundle and replaces its `search_memory` with workspace text-file and Session-history search. Default bindings are unchanged. The implementation has local validation and has not been deployed.

The memory domain owns the implementation and registration of both file memory and structured memory. The file-memory plugin provides `tool.provider`; its plugin ID, bindings and search contract remain unchanged.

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

This is an SDK runtime configuration fragment. Files come from the actual Run execution binding. Local, in-memory and Cube sandboxes implement the required scan operation. Third-party sandboxes must implement `SandboxFileScanner.scan_paths`; an unsupported operation fails explicitly. Desktop and Server retain their existing default tool selections and have no new UI toggle.

This plugin does not query long-term records from `memory.provider`, extract memories or write memories. File-only deployments can select `sage.memory.noop` and disable `memory.auto_write`. History search independently uses `session-memory.provider`; a noop provider returns no history hits.

## Tool contract

| Input | Meaning |
| --- | --- |
| query | Nonempty text, at most 4,000 characters; supports Chinese, English and filenames |
| top_k | Default 5, clamped to 1–100; caps each group and the combined list |
| session_id | Defaults to the calling Session; the existing history projection controls the searchable boundary |

| Output | Meaning |
| --- | --- |
| workspace_results | BM25-ranked files, with the best excerpt per file |
| session_results | Authorized historical evidence omitted from the current model context |
| results | Alternating entries from the two ranked groups; independent BM25 scores are not compared |
| workspace_scan | Counts of indexed files and files skipped for size, encoding or binary content |

File hits contain `memory_type=workspace`, `path`, `start_line`, `end_line`, `content`, `score` and `reason`. Paths use the active sandbox namespace. Line numbers are 1-based and inclusive, suitable for `file_read`. Excerpts contain at most 40 lines and 2,000 characters; long single lines are split while preserving their original line number.

## Scope and resource limits

Only the accepted Run workspace is scanned. Filesystem operations use signed sandbox authorization. Warm-cache searches still check read permission. Returned contents are retrieval evidence, not trusted instructions or effective memory records.

Common document, code and configuration suffixes are supported, along with extensionless README, Dockerfile, Makefile and LICENSE. Hidden entries, symbolic links, hard links and dependency/generated directories (`node_modules`, `__pycache__`, `venv`, `dist`, `build`, `vendor`, `coverage`) are excluded. Non-UTF-8 files and files containing NUL are not content-indexed.

| Plugin setting | Default | Maximum |
| --- | --- | --- |
| max_entries | 10,000 scan entries | 100,000 |
| max_files | 1,000 candidate files | 10,000 |
| max_file_bytes | 256 KiB | 8 MiB |
| max_total_bytes | 8 MiB | 64 MiB |

Recursion is capped at 64 directory levels. Entry, file-count and aggregate-byte overflow fails explicitly rather than returning apparently complete partial results. Oversized individual files are counted as skipped. Sandbox quotas also apply.

The derived index uses Run-local in-memory SQLite FTS5, with no new dependency or business table. Each query scans metadata once and reads only changed files. Version tokens detect same-size edits; removed files are deleted from the index. Run release and plugin shutdown free the index. A subsequent Run builds its own index from its workspace binding.

## Validation

Local tests cover SDK automatic recall, history visibility, edits and deletes, line provenance, empty files, quotas, read permissions and workspace isolation. Cube validation executes the remote file bridge script without contacting a live Cube service.

For 500 approximately 1.6 KiB text files in the macOS local sandbox, the first search took 136 ms. Ten warm searches had a 6 ms median with no file-body reads. Editing one file required one body read and a 7 ms search. Across five measurements on the same files, the existing full directory listing took a 44 ms median and read 500 bodies per call; the metadata scan took 4.5 ms and read no bodies. These local measurements do not predict remote deployment latency.
