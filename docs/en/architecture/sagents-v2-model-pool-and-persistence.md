---
layout: default
title: Model Pool and Persistence
parent: Architecture
nav_order: 8
lang: en
ref: v2-detail-sagents-v2-model-pool-and-persistence
---

{% include lang_switcher.html %}

# v2 Model Pool and Incremental Persistence

This page covers two independent optimizations: reusing model clients instead of repeatedly creating connection objects, and serializing only new events when saving long Sessions. Neither changes conversation content or determines how many tasks may run at once.

## Bounded model-client pool

The Server host owns clients; Runs borrow leases. The same user, model record, protocol, address, model name, and credentials reuse a client. Different users or changed credentials use separate entries. Pool keys are SHA-256 digests of those fields; raw credentials are not exposed.

- `SAGE_SERVER_MAX_MODEL_CLIENTS` defaults to 64 and must be positive. It limits client instances, not HTTP connections. The Scheduler separately limits execution concurrency.
- Concurrent initialization for the same configuration is coalesced. Cancelling one waiter does not cancel initialization shared by other Runs.
- Completion, failure, and cancellation release leases. Only unleased entries can be evicted, in least-recently-borrowed order. Closing entries still count toward capacity.
- A full pool with no evictable entry returns retryable rate-limit error `server.model_pool_full`, rather than accumulating unlimited waiters.
- There is no timed TTL. Idle clients remain until eviction or host shutdown. New Runs after a credential change use new clients; older Runs may finish.
- Shutdown waits for leases before closing clients. Caller cancellation does not interrupt background cleanup; later close calls may wait again. Cleanup failures are reported and stop admission of new clients.
- Externally injected fallback providers remain owned by their original owner.

Size capacity for active users and model configurations. More execution slots with a small client pool may simply cause more rate limiting.

## Incremental SQL event serialization

For MySQL commits, the coordinator serializes only events after the persisted prefix before passing them to the existing transaction. Full snapshot exports still include complete history by default.

If in-memory history is shorter than the persisted prefix, the coordinator exports the complete current history and the SQL transaction replaces old records. Run deletion cleanup and post-commit count updates keep their ordering. The serial writer connection still executes SQL transactions sequentially to preserve locking and commit consistency.

This reduces repeated event serialization, not the cost of Session metadata, command results, or fork-base events. It does not introduce distributed writers.

## Recovery checkpoint retention

SessionStore retains each Run's latest checkpoint and every checkpoint referenced by a Suspension record. Saving a new checkpoint removes superseded, unreferenced points in the same CAS and storage transaction, avoiding repeated copies of history and tool results. Existing Sessions converge on their next checkpoint commit. Canonical events and idempotency receipts remain intact; failed writes restore the previous checkpoints and revisions. The rule applies to in-memory, filesystem, SQL and Redis stores using the existing snapshot and delta-delete formats.

## Redis execution state and MySQL archival

Set `SAGE_SERVER_REDIS_URL=redis://localhost:6379/1` alongside the existing
`SAGE_SERVER_MYSQL_URL` to select `sage.session.redis-mysql`. Without Redis configured,
the Server keeps the existing MySQL backend. SDK Packages can select the same plugin
with required `dsn` and `redis_url`, optional `table_prefix`, `key_prefix`,
`archive_interval_seconds` (default 1) and `retention_seconds` (default 3600).
The default Redis namespace is derived from the database address, database name and
table prefix, excluding credentials. Managed Packages retain isolated namespaces.

Each existing SessionStore commit atomically writes execution state, canonical events,
checkpoints, idempotency results and lookup indexes into Redis. Completion, failure,
cancellation and suspension enqueue the Session for background archival in the same
transaction; every 32 commits also schedules an active Session. The worker appends
contiguous revisions to the existing session_mutations and run_events tables in
transactions of at most 32 deltas and a 256 KiB target. A single indivisible record
above that target is processed alone. Event inserts are limited by both bytes and
128 rows. Each transaction publishes events, mutations, indexes and revision together;
retries resume after the committed SQL revision. No audit tables are added. A newer
Redis revision prevents acknowledgement or expiry of the newer data.

With `SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES=1`, the Redis + MySQL worker checks
archived execution snapshots. A snapshot without active Runs can advance over
independent serial Runs at terminal boundaries. Runs exceeding the foreground
window of 128 revisions replay in a background consistent snapshot. Long journals
use a 4 MiB page target based on MySQL JSON storage size, with oversized rows read
individually. Before publishing, the worker rechecks the Session revision, creation
time, event sequence and original execution snapshot. A concurrent change cancels
the plan. A rolling scan revisits lagging snapshots.

If a legacy snapshot contains a single in-progress serial Run, the worker checks
its identity and replays it to a terminal state. Only the execution snapshot and
Run index change. The journal spanning the legacy snapshot stays intact.

Each segment keeps all revision boundaries and consolidates final state, attachment
references, checkpoints and command receipts in its closing revision. If the
replacement exceeds the MySQL packet limit, the original mutations remain intact.
Events, attachment bytes and historical Runs still consume storage. Cold installs
read the execution snapshot and uncovered suffix. Full exports still replay history.
Redis guards coordinate same-Session cache fills across instances. Each store allows
two simultaneous single-Session cold fills. Track progress with
`session.mysql.segment_compacted` and errors with `session.mysql.segment_retry`.
The execution snapshot can lag committed MySQL state even after the Redis archive
queue drains.

Run commits no longer rewrite a full snapshot every 256 mutations. Background
archival compacts Redis snapshots into chunks of at most 16K characters (64 KiB
in UTF-8), then atomically publishes the base pointer and removes old deltas.
Readers retry a concurrent base switch. Referenced chunks remain persistent while
the Session is active. Legacy inline bases are readable and need a one-time atomic
SQL baseline before incremental archival. All readers must support chunked bases
before deployment. JSON replay and snapshot encoding run off the event loop. Replay
validates changed rows per revision and builds the full state once. Approval expiry
projects current suspended states without loading completed Session histories.

Active and unarchived state has no TTL. Archived, quiescent Session caches expire
after the retention interval and reload from MySQL. Failed archives retain their
data and retry intent in Redis. Cold reads and initial idempotency lookups still
require MySQL availability. On restart, resident Sessions rebuild dispatchable Runs
and pending Sessions are archived. Shutdown waits up to five seconds; unfinished
archival remains recoverable on the next startup. Multiple Sage instances share
one namespace using renewable per-Session guards. Cross-process subscriptions
replay canonical events and shared preview buffers. The Scheduler is selected
independently; shared storage alone does not enable fleet execution.

Deletion atomically writes Redis tombstones and removes lookup indexes before
background SQL deletion. Unique commit tokens resolve ambiguous transaction responses;
unresolved writes force authoritative reload before further operations. Derived caches
live only in Redis and may be rebuilt. Attachment bytes are committed with their
references and subsequently archived to MySQL.

Startup requires `INFO memory` to report `maxmemory_policy=noeviction` and
`INFO persistence` to report `aof_enabled=1`. The Redis account must be able to read
these values. Deployment owns AOF fsync policy: `everysec` can lose about one second
on Redis host failure; `always` provides stricter persistence with a latency cost.
See [Redis persistence](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/)
and [redis-py transactions](https://redis.io/docs/latest/develop/clients/redis-py/transpipe/).
Drain in-flight Runs and pending archives before changing storage modes; never run
the old MySQL writer concurrently against the same tables. Changing the MySQL host
also changes the default Redis namespace: drain the previous namespace first or
explicitly preserve its key_prefix. This change does not
alter deployment configuration or migrate production data.

Lifecycle deltas use `patches.runs` rather than repeatedly serializing unchanged
`start_command` and `request_context`. Initial writes and snapshots retain complete
requests. All readers must support these journal patches before rollout.
For 200 synthetic commits with a fixed 60 KB input, median payload fell from 63650.5
to 2736.5 bytes and median serialization from 0.1984 to 0.0629 ms. These numbers exclude
Redis/MySQL networking, model calls and end-to-end latency.

## Distributed SessionStore and Scheduler plugins

`sage.session.redis-mysql` provides shared Session state. With MySQL and Redis URLs
configured, Server explicitly opts in with
`SAGE_SERVER_SCHEDULER_PLUGIN=sage.scheduler.redis-distributed`.
It selects the independently named `sage.job.redis-distributed` and the scheduler with a 30-second Run
lease, shared global/user quotas, and separate executable queues for managed Apps.
Every node must use identical database, Redis and quota configuration; managed
storage roots must have the same identity on every node. Default selection is unchanged.

The SessionStore has no process-wide owner. Renewable guards serialize individual
Session operations and actor-scoped admission keys. Child admission and tree
deletion additionally coordinate topology changes. Redis transactions check the
operation guard and the worker mutation fence at the actual commit. Cached
aggregates refresh under their local lock; metadata projections read shared state.
Subscriptions poll canonical events every 100 ms by default. Shared preview buffers
retain up to 2048 events for 300 seconds, with explicit epoch/retention gaps.
Archival reuses the existing MySQL tables and revision transactions; it adds no
audit tables. Deleted Session tombstones remain authoritative in Redis.

The Scheduler atomically updates a bounded shared queue snapshot with Redis CAS.
Queues route work to the correct application while sharing quota accounting.
Run mutation guards prevent takeover during a commit; the storage transaction
rejects an expired/replaced guard. Dispatchers reconcile remote completion and
periodically repair accepted Runs missing from the queue. This implementation
prioritizes correctness for bounded queues; a single coordination snapshot is not
a claim of unlimited scheduling throughput. Distributed storage and scheduling
must use the same Redis URL. Distributed scheduling requires a shared store with
commit-time worker fencing; incompatible pairs fail startup.

The unified plugin retains the former distributed implementation's default Redis
prefix (`sage:session:{<identity hash>}:distributed`), journal format and MySQL
tables. Stop all old writers before switching. Replace the former distributed
plugin ID with `sage.session.redis-mysql` and explicitly select the distributed
Scheduler to retain fleet execution. A deployment upgrading the old single-writer
plugin must set `SAGE_SERVER_SESSION_STORE_KEY_PREFIX` (SDK: `key_prefix`) to its
exact previous namespace on every instance, or drain in-flight Runs and pending
archives before adopting the new default prefix. Preserve MySQL table prefixes,
including managed App prefixes. Existing managed namespaces append
`:managed_<app hash>` to an explicit Server prefix, so migrate each namespace
separately or drain its pending state first. Do not overlap old and new writers;
no automatic namespace copying, alias plugin or production migration is performed. The new Job plugin shares
Job state, binary output cursors, request idempotency and global quotas through Redis CAS.
Cancellation runs on the owning node and settles only after process cleanup. The default
Job worker lease is 30 seconds; expiration produces `failed/job.worker_lost`, preserves
existing output and never replays the command. Output and completion publication both
check the owner token and live lease. Terminal TTL, reconnect windows and capacity limits
bound retention. Node shutdown stops only that node's Jobs. Official Shell tools enforce
Run ownership before remote reads or cancellation.

Cross-node workspaces are deferred; there is no `shared_workspace_root` setting.
Local memory databases, workspace files and sandbox processes still need an appropriate
shared-resource or owner-routing deployment strategy. This is not yet a complete cross-node
deployment. A failed process does not migrate its live OS
processes, and lease recovery does not make external tool side effects exactly-once.

## Validation

The project requires Python 3.12+. Use current tests and benchmarks rather than treating historical pass counts as current acceptance results:

```bash
python -m pytest tests/app/v2/server/test_model_pool.py
python scripts/v2/benchmark_session_projection.py --events 10000 --repeats 10
python scripts/v2/benchmark_session_commit.py --commits 200 --input-bytes 60000
python -m pytest tests/sagents/v2/test_redis_mysql_session_store.py tests/sagents/v2/test_mysql_session_archive.py
```

Pool tests cover concurrent initialization, user and credential isolation, capacity, failure, cancellation, slow eviction, and shutdown failures. SQL projection tests cover incremental append, no new events, history truncation, Run deletion, and full export. Mock database connections do not constitute real MySQL acceptance.

The benchmark measures coordinator serialization of synthetic long event lists, excluding SQL, network, model calls, and task completion rates. It cannot be converted into production QPS. Long-running load against real endpoints requires separate validation.

Implementation: [model_pool.py](https://github.com/ZHangZHengEric/Sage/blob/main/app/v2/server/runtime/model_pool.py).

## Anthropic preserved thinking and prefix changes

`AnthropicMessagesConfig` offers the optional
`thinking_prefix_mismatch_behavior="drop_block"` (or `"error"` for diagnostics).
When enabled, the adapter merges `thinking-binding-controls-2026-08-01` into the
`anthropic-beta` header and `block_binding.prefix_mismatch_behavior` into the
thinking configuration. Existing beta values, thinking fields, and configuration
objects are preserved. The standard `extra_body["thinking"]["block_binding"]`
configuration is also supported; the adapter adds the beta header automatically.
Partial thinking configuration is merged with generated adaptive defaults rather
than replacing them. Supplier proxy support for this beta still requires live
validation, and the model must support the selected thinking type.

Response transformations are available through
`ModelResponse.provider_metadata["input_transformations"]` (the field is absent
when the upstream response does not provide it). Keep `drop_block` enabled on
subsequent requests while old signed history remains after compaction.

Without explicit binding controls, the adapter uses `prefix_digest` in each new
response's `provider_state` to validate the serialized system, tools, and preceding
messages. Validation proceeds response by response, removing `thinking` and
`redacted_thinking` from mismatched segments while preserving text, tool calls,
and tool results without mutating stored history. Later responses are validated
against the already cleaned prefix, preserving valid thinking generated after
cleanup. Blocks without fingerprints after a mismatch continue to be stripped
until a response passes prefix validation. Fingerprints persist with responses; different
Runs, provider instances, and child agents do not share a mutable baseline.
Legacy provider state has no fingerprint, so the adapter does not guess its
origin: use the official `drop_block` control for those histories. With explicit
binding controls, upstream validation takes precedence so its diagnostics remain
visible.

New responses also preserve original content-block order to avoid regrouping
interleaved text, thinking, and tool calls. Existing histories containing only
`thinking_blocks` remain readable.

These measures provide protocol protection after prefix changes; they do not
make context assembly append-only. The assembler still rebuilds system content
and injects runtime context into the latest user message; context in older user
messages may also be stripped. Separating session-level system instructions,
Run-level dynamic information, and durable views of messages actually sent, as
well as updating dynamic information through appended messages, still requires
context-management changes. Do not attribute signature failures without visible
prefix changes to compaction or dynamic system content; use wire diagnostics to
inspect response-block replay and the requests actually received by the supplier.

Reference: [Anthropic preserved thinking](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking).

With binding controls enabled, `reasoning_mode="minimum"` uses adaptive thinking
with the lowest supported adaptive effort from the capability profile. Unprobed
routes use `low`; an explicitly empty supported-effort list omits effort. This
path never combines binding with disabled thinking or sends temperature/top_p,
and preserves the configured display setting.
