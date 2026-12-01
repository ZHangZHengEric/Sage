---
layout: default
title: Optional structured memory
nav_exclude: true
lang: en
ref: v2-memory-semantic
---

{% include lang_switcher.html %}

# Optional structured memory

The new semantic memory engine is opt-in. Existing SDK, Desktop, Server, Claw files, memory databases and default selections keep their existing behavior. This implementation is local and has not been deployed. It includes no old-data migration; built-in memory storage uses local SQLite.

## Ownership

| Component | Responsibility |
| --- | --- |
| SessionStore | Canonical history, tool outcomes and publication facts |
| managed SQLite | Effective records, revisions, receipts, forget barriers, staged operations and durable learning tasks |
| semantic plugin | Explicit operations, profiles and publication-driven learning |
| source-feed | Host-authorized enumeration, evidence reads and authorization rechecks |

Implementations live in `plugins/semantic/` and `plugins/managed_sqlite/`. Domain contracts and registration stay outside those plugins. The new tables belong to a dedicated plugin database; they do not extend the existing business database or add an audit log.

The semantic plugin owns `SemanticMemoryService`, `SemanticSessionAccess`, admission policy, search projections and learning requests. Legacy memory coordination and Session access retain their original implementations. Framework changes are limited to opt-in composition, lifecycle wiring. Engines and source feeds belong to Agent revisions rather than App startup. App Session deletion uses the same plugin guard only when an engine is explicitly selected, borrowing existing stores.

## Initialization

When a conversation selects the plugin, constructing its store automatically creates the directory and `semantic-memory.sqlite3`. No manual initialization or separate `path` configuration is required. It shares the host's existing memory root with the official `memory.sqlite3`: `<data_root>/runtime/memory/` on Server and `<state_root>/memory/` in the SDK.

The complete schema is published atomically with mode 0600; concurrent creators reuse the completed database. Existing files are validated, never overwritten or automatically upgraded. Invalid schemas fail explicitly. Import, registration and unselected defaults do not create the database. There is no migration or old-memory import.

## Explicit bindings

Configure `runtime.capabilities` for the selected application or new Agent revision. The host supplies the workspace, Session and identity:

```yaml
capabilities:
  execution.binding:
    plugin: sage.execution.binding.local-workspace
    config:
      workspace: /absolute/path/workspace
  memory.provider:
    plugin: sage.memory.managed-sqlite
  memory.engine:
    plugin: sage.memory.engine.semantic
  memory.source-feed:
    plugin: sage.memory.source-feed.sessions
    config:
      context:
        actor:
          principal_id: user-a
          principal_type: user
          tenant_id: tenant-a
      scopes:
        - tenant_id: tenant-a
          principal_id: user-a
          agent_id: agent-a
          workspace_id: workspace-a
      session_ids: [session-a]
  context.segment-provider:
    - plugin: sage.context.memory-profile
      name: memory-profile
  tool.provider:
    - plugin: sage.memory.tools.semantic
```

Retain other required bindings. This is a configuration fragment, not a full deployment configuration. The Agent must also explicitly grant `search_memory` and any structured write tools in `tools`.

| Capability | Plugin | Requirement |
| --- | --- | --- |
| memory.provider | sage.memory.managed-sqlite | Inherits the host memory root; creates its own file automatically |
| memory.engine | sage.memory.engine.semantic | Managed-mutations provider |
| memory.source-feed | sage.memory.source-feed.sessions | Trusted context, scopes and selected root Session IDs |
| context.segment-provider | sage.context.memory-profile | Run services and execution.binding |
| tool.provider | sage.memory.tools.semantic | Run services, execution.binding and Agent tool grants |

The Server can use `com.sage.server.memory-source-feed` with `owner_id`, `catalog_agent_id` and `scopes`, reusing its existing workspace ownership catalog. None of these selections is a new default. `runtime.start_workers=false` disables the learning worker.

This change covers optional SDK plugins and Server integration. Desktop keeps its existing default flow, without new plugin configuration, file-loading switches or learning-worker wiring.

Select `sage.memory.tools.semantic` instead of `sage.tool.official`: it reuses standard tools and replaces legacy memory search. The plugin owns search projection, deduplication and Run cache cleanup; official tool implementations remain unchanged. All memory registrations use the existing `memory/registrations.py`.

The bundle preserves the standard `official` offer name, cancellation and Run cleanup features. Server selects it for ordinary catalog Agents only after explicit engine opt-in, retaining external tools and explicit Package tool declarations.

## Operations

| Tool | Inputs | Behavior |
| --- | --- | --- |
| remember_memory | content, kind | Stable ID and durable receipt |
| get_memory | memory_id | Current active record and revision |
| revise_memory | memory_id, expected_revision, content | CAS correction or conflict |
| forget_memory | memory_id, expected_revision | Remove effective content and suppress old sources |
| search_memory | query, top_k | Separate effective memory and historical evidence |

Explicit operations commit immediately in ordinary Runs. Snapshot-isolated operations remain private and return `pending_publication`; only publication applies the batch. A conflicting batch is blocked and cleared without stopping later source delivery. Durable idempotency receipts reject a reused key with a different intent.

Forget barriers use the original Session + Run identity. Changing a tool, publication or algorithm version cannot bypass them. Old worker generations and expired leases cannot commit. New session-scoped memory derives its namespace from the canonical RunSnapshot Session ID and the Session creation token. Each child Agent freezes its own read/write switches and keeps its private scope; child memory is never automatically promoted to the root.

## Learning and recovery

Publication only persists a source task and wakes a worker. The worker uses the frozen Agent model through the existing provider, with bounded extraction and FTS/BM25 consolidation. User statements, assistant suggestions and actual tool results remain distinct. Assistant suggestions alone cannot become effective facts; empty extraction is valid.

Claims use durable leases and increasing fencing tokens. Database-time guards, memory changes and task completion commit atomically. Authorization is checked again after inference without rereading all evidence. Missing or revoked sources cancel their tasks. Repeated bounded sweeps recover the publication-to-enqueue crash window and late snapshot publication; the cursor is a sweep position, not a publication watermark.

| Budget | Default / limit |
| --- | --- |
| Reference selected Session tree | 200 Sessions, fail explicitly when exceeded |
| Worker scopes | 100 |
| Source events | 2,000, configurable up to 10,000 |
| Extraction source bytes | 64,000 |
| Merge candidates | 50 |
| Model decisions per batch | 20 |

Different frozen configurations have different source-task versions. Retain matching workers or drain their tasks before retiring a configuration.

Admission receipts persist actor, intent and frozen authority generation, so generated Session IDs and FORK replay survive workspace clearing. Publication checks the exact pending batch in its write transaction; concurrent new operations and temporary deletion fences never erase unpublished bodies.

Deletion preparation atomically records the Session incarnation and fence in the dedicated store. Canonical deletion checks ownership and the prepared tree under existing locks. Definite rejection rolls back each attempt independently; an unknown commit outcome retains its recovery record and fence. Startup and bounded background sweeps purge missing/replaced incarnations or retry explicitly marked rollbacks. Live pending deletions remain fenced until retried. Read-only configurations can run cleanup without learning. Disabling workers retains startup and deletion-entry reconciliation. SQL acknowledgement errors in the plugin’s conditional deletion invalidate affected cached heads before reconciliation.

Deleted selected Sessions no longer stop other sources. Per-source authorization revocation cancels queued work, while page enumeration still rejects unauthorized access. Background Runs follow their origin chain for publication review and workspace authority.

## Verification

Isolated tests cover storage, tools, publication, recovery, child scopes and inert defaults. SDK and Server plugin tests pass locally. Real-model evaluation, external-database validation and deployment remain unperformed.

The current Server host sets `start_workers=False`: learning tasks remain durable, but Server background learning is not wired yet. Existing dispatcher behavior is unchanged.
