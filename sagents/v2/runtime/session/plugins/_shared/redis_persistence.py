"""Redis persistence with a pluggable SQL archive for the unified SessionStore.

Redis requires AOF persistence and noeviction. Active, unarchived state has no TTL.
Coordination and subscriptions are provided by the public Redis/SQL plugin.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterable
from contextlib import aclosing
from typing import Any, TYPE_CHECKING, cast

if TYPE_CHECKING:
    from .redis_session import RedisSessionCoordination
from sagents.v2.runtime.session.run_metadata import RunMetadata

from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.run_state import RunState, SessionConcurrencyMode, TERMINAL_RUN_STATES
from sagents.v2.runtime.observability.logs import get_logger
from sagents.v2.runtime.observability.timing import record_framework_phase
from sagents.v2.runtime.session.journal import RunRowSnapshot
from .aggregate import (
    SessionJournalReplay, _DEFER_TERMINAL_EVENT_COUNT, _LARGE_AGGREGATE_EVENT_COUNT, _aggregate_json_parts, _has_large_event_history, _json,
    _LOCATION_KINDS, _principal_lookup_key,
)
from .redis_heads import RedisManagedSessionHeads
from .redis_archive import RedisArchiveProtocol
from .redis_metadata import metadata_index_keys, prepare_run_metadata, publish_run_metadata


LOGGER = get_logger(__name__)
_STOPPED = TERMINAL_RUN_STATES | {RunState.SUSPENDED}
_EVENT_TAIL_ROWS = 256
_EVENT_TAIL_ROW_BYTES = 16 * 1024
_MAX_ARCHIVED_LOAD_DELTA_REVISIONS = 128
_MAX_ARCHIVED_LOAD_DELTA_BYTES = 8 * 1024 * 1024
_ARCHIVED_REPLAY_PAGE_ROWS = 32
_ARCHIVED_SNAPSHOT_RUN_BATCH = 8
_ARCHIVED_SNAPSHOT_EVENT_BATCH = 128
_SESSION_HEAD_FIELDS = (
    "session_id", "revision", "last_sequence", "active_serial_run_id",
    "parent_session_id", "created_at", "updated_at",
)


class _ExecutionProjectionChanged(Exception):
    """The Redis head and SQL execution projection must be read again."""


class RedisSessionPersistence(RedisArchiveProtocol, RedisManagedSessionHeads):
    durable_history_pages = False
    _uses_scoped_run_deltas = True
    _supports_archived_fork_prefix = True
    archive_batch_rows = 32
    archive_batch_bytes = 256 * 1024
    snapshot_chunk_chars = 16 * 1024

    def __init__(
        self,
        dsn,
        *,
        redis_url,
        table_prefix=None,
        key_prefix=None,
        archive_interval_seconds=1.0,
        retention_seconds=3600,
        **kwargs,
    ):
        if not redis_url or archive_interval_seconds <= 0 or retention_seconds < 1:
            raise ValueError(
                "Redis URL, positive archive interval and retention are required"
            )
        super().__init__(dsn, table_prefix=table_prefix, **kwargs)
        identity = self._archive_identity(dsn)
        identity["table_prefix"] = self.table_prefix
        digest = hashlib.sha256(_json(identity).encode()).hexdigest()[:24]
        self.key_prefix = key_prefix or f"sage:session:{{{digest}}}:distributed"
        self.redis_url = redis_url
        self.archive_interval_seconds = float(archive_interval_seconds)
        self.retention_seconds = int(retention_seconds)
        # redis-py does not narrow its bytes/str return types for decode_responses;
        # keep the optional transport boundary dynamic, including injected clients.
        self._redis: Any = None
        self._archive = self._archive_type(
            dsn,
            table_prefix=table_prefix,
            provision_schema=self._provision_schema,
            max_connections=self._connection_budget.max_connections,
            max_pending_connections=self._connection_budget.max_pending_connections,
            connection_acquire_timeout_seconds=self._connection_budget.connection_acquire_timeout_seconds,
        )
        self._redis_ready = False
        self._redis_init_lock = asyncio.Lock()
        self._archive_lock = asyncio.Lock()
        self._cold_slots = asyncio.Semaphore(2)
        self._worker = None
        self._wake = asyncio.Event()
        self._recovery_required = set()
        self._archived_serial_prefix: dict[str, int] = {}
        self._indexed_revision_boundaries: set[str] = set()
        self._active_run_ids: dict[str, set[str]] = {}
        self._start_lookup_scopes: dict[str, set[tuple[str, ...]]] = {}
        self._materialized_run_ids: dict[str, set[str]] = {}
        self._pending_ledger_release: dict[str, int] = {}

    def _key(self, name):
        return f"{self.key_prefix}:{name}"

    def _history_event_reader(self):
        return self._archive

    def _session_key(self, sid):
        return self._key(f"session:{sid}")

    def composition_identity(self):
        return {
            "plugin": self.redis_plugin_id,
            "table_prefix": self.table_prefix,
            "key_prefix": self.key_prefix,
            "format": self.format_version,
        }

    def _storage_error(self, message):
        return SageV2Error(
            RuntimeErrorInfo(
                code="session_store.redis_unavailable",
                category=ErrorCategory.RESOURCE_LOST,
                message=message,
                safe_to_resume=True,
            )
        )

    @staticmethod
    async def _retry_transaction(operation):
        from redis.exceptions import WatchError

        for attempt in range(5):
            try:
                return await operation()
            except WatchError:
                if attempt == 4:
                    raise

    @staticmethod
    def _lookup_key(values):
        return _json(list(values))

    def _durable_event_tail(self, run_id):
        return self._key("durable-event-tail:" + run_id)

    @staticmethod
    def _event_head_field(run_id):
        return "event_head:" + run_id

    def _event_tail_changes(self, mutation):
        appends = mutation["appends"].get("run_events", {})
        replacements = mutation["replacements"].get("run_events", {})
        changed_runs = {
            row["run_id"]: row["last_run_sequence"]
            for row in (*mutation["upserts"].get("runs", ()), *mutation["patches"].get("runs", ()))
        }
        tails = {}
        for rid, head in changed_runs.items():
            events = replacements.get(rid, appends.get(rid, ()))
            members = {}
            for event in events[-_EVENT_TAIL_ROWS:]:
                data = event["data"]
                item = data.get("item") if data.get("kind") == "item" else None
                if item and any(
                    isinstance(value, str) and len(value) > _EVENT_TAIL_ROW_BYTES
                    for block in item["data"].get("content", ())
                    for value in (block.get("text"), block.get("uri"))
                ):
                    # The durable delta already carries this Item. A single
                    # oversized text or inline URI cannot fit in the read index.
                    continue
                raw = _json(event)
                if len(raw) <= _EVENT_TAIL_ROW_BYTES and len(raw.encode("utf-8")) <= _EVENT_TAIL_ROW_BYTES:
                    members[raw] = event["run_sequence"]
            tails[rid] = (head, members, rid in replacements)
        return tails

    async def _commit_storage_locked(self, sid):
        await self._ensure_ready()
        started = time.perf_counter()
        expected = self._persisted_session_revisions.get(sid)
        mutation = self._session_mutation_locked(
            sid, latest_revision_only=expected is not None
        ).model_dump(
            mode="json", exclude={"kind"}
        )
        head = mutation["upserts"]["sessions"][0]
        revision = int(head["revision"])
        deferred = self._deferred_run_events.get(sid, frozenset())
        if any(
            run_id in deferred and self._run_events.get(run_id)
            for kind in ("appends", "replacements")
            for run_id in mutation[kind].get("run_events", ())
        ):
            raise RuntimeError("cannot change a deferred Run event ledger")
        # Full snapshots are compacted by the archive worker, never by a Run commit.
        compact = expected is None
        if compact:
            encoded = _json(self._dump_session_state_locked(sid))
        else:
            # Redis accepts the wire bytes directly. Reuse their size for
            # cache accounting and logs instead of repeatedly encoding a delta.
            encoded = _json(mutation).encode("utf-8")
        payload_bytes = len(encoded.encode("utf-8")) if isinstance(encoded, str) else len(encoded)
        staged_base = None
        if compact and payload_bytes > self.archive_batch_bytes:
            staged_base = await self._stage_snapshot(encoded)
        upserts, deletes = mutation["upserts"], mutation["deletes"]
        added_locations = self._location_rows(sid, upserts)
        removed_locations = {
            (identity_key, str(identity[0]), sid)
            for collection, identity_key in _LOCATION_KINDS
            for identity in deletes.get(collection, ())
        } - added_locations
        added_starts = {row[:3] for row in self._start_key_rows(sid, upserts)}
        removed_starts = {
            (tenant_id or "", _principal_lookup_key(principal_type or "", principal_id), key)
            for tenant_id, principal_type, principal_id, key in deletes.get("start_idempotency", ())
        } - added_starts
        changed_runs = {
            entry["run_id"]: self._runs[entry["run_id"]]
            for entries in (upserts.get("runs", ()), mutation["patches"].get("runs", ()))
            for entry in entries
        }
        deleted_runs = [row[0] for row in deletes.get("runs", ())]
        active = self._active_run_ids.get(sid, set()).difference(changed_runs, deleted_runs)
        active.update(rid for rid, row in changed_runs.items() if row.state not in TERMINAL_RUN_STATES)
        stopped = any(
            row["state"] in _STOPPED
            for row in [
                *mutation["upserts"].get("runs", ()),
                *mutation["patches"].get("runs", ()),
            ]
        )
        active_runs = tuple(self._runs[rid] for rid in active)
        quiescent = all(row.state in _STOPPED for row in active_runs)
        suspended = any(row.state == RunState.SUSPENDED for row in active_runs)
        intents = [
            {"run": self._run_snapshot(row).model_dump(mode="json"),
             "context": row.request_context.model_dump(mode="json")}
            for row in active_runs
            if self._is_dispatchable_run(row) and row.request_context is not None
        ]
        attachments = {
            identity: base64.b64encode(content).decode("ascii")
            for identity, content in self._pending_attachments(sid)
        }
        commit_id = uuid.uuid4().hex
        key = self._session_key(sid)
        tails = self._event_tail_changes(mutation)
        metadata_keys = metadata_index_keys(self, sid)
        metadata_updated = {
            row["run_id"] for row in (
                *mutation["upserts"].get("runs", ()), *mutation["patches"].get("runs", ())
            )
            if "state" in row
        }

        async def write():
            async with self._redis.pipeline() as pipe:
                await cast("RedisSessionCoordination", self)._owned(pipe, key)
                # All these fields belong to the same watched Session revision.
                fields = [self._event_head_field(rid) for rid in tails]
                previous, indexed_revision, index_epoch, metadata_revision, snapshot_token, archive_base, deleted, *old_heads = await pipe.hmget(
                    key, ("revision", "event_index_revision", "event_index_epoch",
                          "run_metadata_revision", "base_snapshot", "base_archive", "deleted", *fields),
                )
                if expected is not None and previous is None and deleted != "1":
                    # An archived base may have expired since the last access.
                    # Republish it outside WATCH and retry with fresh fences.
                    await pipe.reset()
                    if await self._fetch_session(sid) is not None:
                        from redis.exceptions import WatchError
                        raise WatchError("archived Session reloaded")
                restoring = expected is None and sid in self._backup_restores.get()
                if restoring and deleted == "1":
                    previous = None
                if previous != (str(expected) if expected is not None else None):
                    raise self._conflict(
                        "session.revision_conflict",
                        f"Redis Session revision changed for {sid}",
                    )
                old_fields = await pipe.hkeys(key) if compact else ()
                parent = head.get("parent_session_id")
                old_parent = await pipe.hget(self._key("parents"), sid) if parent else None
                if staged_base:
                    token, parts = staged_base
                    staged_key = self._key(f"snapshot:{token}")
                    await pipe.watch(staged_key)
                    if await pipe.hlen(staged_key) != parts:
                        raise self._storage_error(
                            "Redis snapshot staging expired before publication"
                        )
                # A mixed-version writer can advance the ledger without
                # maintaining the derived tail. Retire those heads on the
                # first subsequent indexed commit.
                if compact or previous != indexed_revision or not index_epoch:
                    index_epoch = commit_id
                metadata_current = metadata_revision == previous
                rebuild_metadata = compact or (not archive_base and not metadata_current)
                owner, metadata = prepare_run_metadata(
                    self, sid, (
                        self._runs[rid] for rid in self._session_run_ids_locked(sid)
                    ) if rebuild_metadata else (
                        self._runs[rid] for rid in metadata_updated
                    )
                )
                metadata_ids = tuple(dict.fromkeys((*metadata, *deleted_runs)))
                old_metadata = (
                    dict(zip(metadata_ids, await pipe.hmget(metadata_keys[1], metadata_ids), strict=True))
                    if not rebuild_metadata and metadata_current and metadata_ids else {}
                )
                pipe.multi()
                if restoring:
                    pipe.hdel(
                        key,
                        "deleted",
                        "delete_id",
                        "archived_revision",
                        "archived_prefix",
                        "base",
                        "base_snapshot",
                        "base_parts",
                        "base_revision",
                        "base_archive",
                    )
                    if snapshot_token:
                        pipe.delete(self._key(f"snapshot:{snapshot_token}"))
                if compact:
                    stale = [field for field in old_fields if field.startswith("d:")]
                    if stale:
                        pipe.hdel(key, *stale)
                values = {
                    "revision": revision,
                    "last_sequence": head["last_sequence"],
                    "commit_id": commit_id,
                    "session_head": _json([
                        commit_id, head.get("owner"),
                        {field: head.get(field) for field in _SESSION_HEAD_FIELDS},
                    ]),
                    "quiescent": "1" if quiescent else "0",
                    "activity_revision": revision,
                    "activity_commit": commit_id,
                    "has_nonterminal": int(not quiescent or suspended),
                    "has_suspended": int(suspended),
                    "dispatch_revision": revision,
                    "dispatch_intents": _json(intents),
                    "event_index_revision": revision,
                    "event_index_epoch": index_epoch,
                    "run_metadata_revision": revision if rebuild_metadata or metadata_current else "",
                    "run_metadata_owner": owner,
                }
                if quiescent and not suspended and not archive_base:
                    from sagents.v2.runtime.artifact.video_storage import VIDEO_COPY_RECEIPT_PREFIX
                    # Hosted copies require external cleanup before references
                    # disappear. Only ordinary terminal trees can be tombstoned
                    # using their reverse lookup fields alone.
                    if not any(a.startswith(VIDEO_COPY_RECEIPT_PREFIX) for a in self._sessions[sid].attachments):
                        rows = (self._persisted_locations.get(sid, set()) - removed_locations) | added_locations
                        starts = (self._start_lookup_scopes.get(sid, set()) - removed_starts) | added_starts
                        values["cleanup_lookups"] = _json([
                            [self._lookup_key((kind, identity)) for kind, identity, _ in rows],
                            [self._lookup_key(scope) for scope in starts],
                        ])
                        values["cleanup_revision"] = revision
                    else:
                        values["cleanup_revision"] = ""
                else:
                    values["cleanup_revision"] = ""
                if archive_base:
                    pipe.hdel(key, "cleanup_lookups")
                if rebuild_metadata or metadata_current:
                    publish_run_metadata(pipe, metadata_keys, rebuild=rebuild_metadata, members=metadata,
                                         previous=old_metadata, deleted=deleted_runs)
                for metadata_key in metadata_keys:
                    pipe.persist(metadata_key)
                for (rid, (event_head, members, replaced)), old_head in zip(tails.items(), old_heads, strict=True):
                    tail = self._durable_event_tail(rid)
                    if replaced or not old_head or old_head.partition(":")[0] != index_epoch:
                        pipe.delete(tail)
                    if members:
                        pipe.zadd(tail, members)
                    pipe.zremrangebyscore(tail, "-inf", event_head - _EVENT_TAIL_ROWS)
                    pipe.expire(tail, min(self.retention_seconds, 300))
                    values[self._event_head_field(rid)] = f"{index_epoch}:{event_head}"
                for rid in deleted_runs:
                    pipe.hdel(key, self._event_head_field(rid))
                    pipe.delete(self._durable_event_tail(rid))
                if staged_base:
                    token, parts = staged_base
                    values.update(
                        base_snapshot=token, base_parts=parts, base_revision=revision
                    )
                    pipe.persist(self._key(f"snapshot:{token}"))
                else:
                    values["base" if compact else f"d:{revision}"] = encoded
                    if compact:
                        values["base_revision"] = revision
                pipe.hset(key, mapping=values)
                pipe.persist(key)
                if snapshot_token and not restoring:
                    pipe.persist(self._key(f"snapshot:{snapshot_token}"))
                pipe.sadd(self._key("resident"), sid)
                if any(
                    (row.get("start_command") or {}).get("background_of_run_id")
                    for row in mutation["upserts"].get("runs", ())
                ):
                    pipe.sadd(self._key("background_delivery"), sid)
                if intents:
                    pipe.sadd(self._key("dispatch_sessions"), sid)
                else:
                    pipe.srem(self._key("dispatch_sessions"), sid)
                if suspended:
                    pipe.sadd(self._key("suspended"), sid)
                else:
                    pipe.srem(self._key("suspended"), sid)
                if stopped or quiescent or revision % self.archive_batch_rows == 0:
                    pipe.sadd(self._key("pending"), sid)
                for kind, identity, _ in added_locations:
                    pipe.hset(
                        self._key("locations"), self._lookup_key((kind, identity)), sid
                    )
                for kind, identity, _ in removed_locations:
                    pipe.hdel(
                        self._key("locations"), self._lookup_key((kind, identity))
                    )
                for scope in added_starts:
                    pipe.hset(self._key("starts"), self._lookup_key(scope), sid)
                for scope in removed_starts:
                    pipe.hdel(self._key("starts"), self._lookup_key(scope))
                if parent and parent != old_parent:
                    order = self._key("child-edges:v2")
                    if old_parent is not None:
                        pipe.zrem(order, old_parent + "\0" + sid)
                    pipe.hset(self._key("parents"), sid, parent)
                    pipe.zadd(order, {parent + "\0" + sid: 0})
                if attachments:
                    pipe.hset(self._key(f"attachments:{sid}"), mapping=attachments)
                pipe.persist(self._key(f"attachments:{sid}"))
                pipe.persist(self._key(f"derived:{sid}"))
                await pipe.execute()

        transaction_started = time.perf_counter()
        record_framework_phase("redis_commit_preparation", transaction_started - started)
        try:
            await self._retry_transaction(write)
        except Exception:
            # A lost response may follow a successful EXEC. Resolve the unique
            # commit token before allowing the coordinator to roll back memory.
            self._recovery_required.add(sid)
            if await self._redis.hget(key, "commit_id") != commit_id:
                raise
        finally:
            record_framework_phase("redis_commit_transaction", time.perf_counter() - transaction_started)
        self._recovery_required.discard(sid)
        self._active_run_ids[sid] = active
        materialized = self._materialized_run_ids.setdefault(sid, set())
        materialized.difference_update(deleted_runs)
        materialized.update(changed_runs.keys() - deferred)
        locations = self._persisted_locations.setdefault(sid, set())
        locations.difference_update(removed_locations)
        locations.update(added_locations)
        scopes = self._start_lookup_scopes.setdefault(sid, set())
        scopes.difference_update(removed_starts)
        scopes.update(added_starts)
        self._loaded_session_ids.add(sid)
        self._persisted_session_revisions[sid] = revision
        self._persisted_mutation_counts[sid] = 0 if compact else self._persisted_mutation_counts.get(sid, 0) + 1
        self._session_cache.pin(sid)
        self._session_cache.evicted_suspended.discard(sid)
        self._session_cache.touch(sid, charge=4 * payload_bytes)
        if (compact and sid not in self._backup_restores.get()
                and callable(getattr(self._archive, "_query_revision_sequence", None))):
            self._indexed_revision_boundaries.add(sid)
        if sid in self._indexed_revision_boundaries:
            self._retain_revision_head(self._sessions[sid])
        self._forget_attachment_bytes(sid)
        if stopped or quiescent or revision % self.archive_batch_rows == 0:
            self._wake.set()
        LOGGER.debug(
            "session.redis.commit",
            "Redis Session commit completed",
            session_id=sid,
            revision=revision,
            payload_bytes=payload_bytes,
            snapshot=compact,
            duration_ms=round((time.perf_counter() - started) * 1000, 3),
        )

    def _decode_hot(self, fields):
        if "_replayed" in fields:
            return fields["_replayed"]
        base = json.loads(fields["base"])
        deltas = sorted(
            (int(field[2:]), value)
            for field, value in fields.items()
            if field.startswith("d:")
        )
        return self._replay_mutations(
            base, deltas, int(fields["revision"]), int(fields["last_sequence"])
        )

    async def _read_hash_fields(self, key, names):
        """Pipeline small HMGET commands without accumulating an unbounded reply."""
        values = []
        for batch_start in range(0, len(names), 256):
            async with self._redis.pipeline(transaction=False) as pipe:
                for start in range(batch_start, min(batch_start + 256, len(names)), 8):
                    pipe.hmget(key, names[start : start + 8])
                for rows in await pipe.execute():
                    values.extend(rows)
        return values

    async def _read_hot_header(self, key, *, include_archive=False):
        names = (
            "revision",
            "last_sequence",
            "deleted",
            "base_revision",
            "base_snapshot",
            "base_parts",
            "base_archive",
            "commit_id",
        )
        if include_archive:
            names += ("archived_revision",)
        values = await self._redis.hmget(key, names)
        return {name: value for name, value in zip(names, values) if value is not None}

    async def _read_snapshot_base(self, key, fields):
        if token := fields.get("base_snapshot"):
            parts = await self._read_hash_fields(
                self._key(f"snapshot:{token}"),
                [str(i) for i in range(int(fields["base_parts"]))],
            )
            return "".join(parts) if all(part is not None for part in parts) else None
        return await self._redis.hget(key, "base")

    async def _read_hot(self, key, *, initial_header=None):
        """Read an immutable base plus a bounded range of deltas, retrying compaction races."""
        for attempt in range(5):
            fields = initial_header if attempt == 0 and initial_header is not None else await self._read_hot_header(key)
            if fields.get("deleted") == "1":
                return fields
            if "revision" not in fields:
                return {}
            if "base_archive" in fields:
                header, payload = await self._replay_hot(key, initial_header=fields)
                return {**header, "_replayed": payload} if payload is not None else header
            base = await self._read_snapshot_base(key, fields)
            if base is None:
                continue
            fields["base"] = base
            if "base_revision" in fields:
                base_revision = int(fields["base_revision"])
            else:
                base_revision = await asyncio.to_thread(
                    lambda: int(json.loads(fields["base"])["sessions"][0]["revision"])
                )
            keys = [
                f"d:{i}" for i in range(base_revision + 1, int(fields["revision"]) + 1)
            ]
            rows = await self._read_hash_fields(key, keys)
            missing = any(row is None for row in rows)
            fields.update(zip(keys, rows))
            current = await self._redis.hmget(
                key, ("base_snapshot", "base_revision", "deleted")
            )
            if not missing and current == [
                fields.get("base_snapshot"),
                fields.get("base_revision"),
                fields.get("deleted"),
            ]:
                return fields
        raise self._conflict(
            "session.revision_conflict", "Redis Session base changed during loading"
        )

    async def _stage_snapshot(self, encoded):
        return await self._stage_snapshot_chunks(
            encoded[start : start + self.snapshot_chunk_chars]
            for start in range(0, len(encoded), self.snapshot_chunk_chars)
        )

    def _archive_snapshot_chunks(self, payload):
        pending, size = [], 0
        for part in _aggregate_json_parts(payload):
            start = 0
            while start < len(part):
                stop = min(len(part), start + self.snapshot_chunk_chars - size)
                pending.append(part[start:stop])
                size += stop - start
                start = stop
                if size == self.snapshot_chunk_chars:
                    yield "".join(pending)
                    pending, size = [], 0
        if pending:
            yield "".join(pending)

    async def _stage_snapshot_chunks(self, chunks):
        token = uuid.uuid4().hex
        key = self._key(f"snapshot:{token}")
        count = 0
        batch, size = [], 0

        async def upload():
            async with self._redis.pipeline(transaction=True) as pipe:
                for index, chunk in batch:
                    pipe.hset(key, str(index), chunk)
                pipe.expire(key, max(60, self.retention_seconds))
                await pipe.execute()

        async def as_async():
            for chunk in chunks:
                yield chunk

        stream = chunks if isinstance(chunks, AsyncIterable) else as_async()
        async for chunk in stream:
            count += 1
            chunk_size = len(chunk.encode("utf-8"))
            if batch and (
                len(batch) >= 32 or size + chunk_size > self.archive_batch_bytes
            ):
                await upload()
                batch, size = [], 0
            batch.append((count - 1, chunk))
            size += chunk_size
        if batch:
            await upload()
        return token, count

    async def _stream_archived_snapshot(self, sid, payload):
        """Build the existing full wire format without installing old Run events."""
        archive = self._archive
        deferred = set(payload["_deferred_run_events"])
        compact = {key: value for key, value in payload.items()
                   if key not in {"_deferred_run_events", "_mutation_count", "run_events"}}

        def run_batches():
            batch, count = [], 0
            for row in payload["runs"]:
                size = row["last_run_sequence"] if row["run_id"] in deferred else 0
                if batch and (len(batch) == _ARCHIVED_SNAPSHOT_RUN_BATCH or count + size > _ARCHIVED_SNAPSHOT_EVENT_BATCH):
                    yield batch
                    batch, count = [], 0
                batch.append(row)
                count += size
            if batch:
                yield batch

        async def ledgers(cursor):
            for batch in run_batches():
                boundaries = {
                    row["run_id"]: row["last_run_sequence"] for row in batch
                    if row["run_id"] in deferred and row["last_run_sequence"] <= _ARCHIVED_SNAPSHOT_EVENT_BATCH
                }
                short = await archive._read_short_run_ledgers(cursor, sid, boundaries) if boundaries else {}
                for row in batch:
                    rid = row["run_id"]
                    if rid in short:
                        yield rid, short.pop(rid), None
                    elif rid in deferred:
                        yield rid, (), row["last_run_sequence"]
                    else:
                        yield rid, payload["run_events"].get(rid, ()), None

        async def parts():
            # The compact encoder's final closing brace is replaced by the
            # wire-compatible event map streamed from the SQL archive.
            fragments = iter(_aggregate_json_parts(compact))
            previous = next(fragments)
            for part in fragments:
                yield previous
                previous = part
            yield ',"run_events":{'
            async with archive._reader_connection() as connection:
                await archive._begin_snapshot(connection)
                async with connection.cursor() as cursor:
                    separator = ""
                    async with aclosing(ledgers(cursor)) as batches:
                        async for run_id, rows, through in batches:
                            yield separator + _json(run_id) + ":["
                            separator = ","
                            if through is not None:
                                async with aclosing(archive._run_event_rows(cursor, sid, run_id, through=through)) as events:
                                    async for event in events:
                                        if event.run_sequence != 1:
                                            yield ","
                                        yield event.model_dump_json()
                            else:
                                for index, value in enumerate(rows):
                                    if index:
                                        yield ","
                                    yield value.model_dump_json() if isinstance(value, RuntimeEvent) else _json(value)
                            yield "]"
            yield "}}"

        pending, size = [], 0
        async with aclosing(parts()) as values:
            async for part in values:
                start = 0
                while start < len(part):
                    stop = min(len(part), start + self.snapshot_chunk_chars - size)
                    pending.append(part[start:stop])
                    size += stop - start
                    start = stop
                    if size == self.snapshot_chunk_chars:
                        yield "".join(pending)
                        pending, size = [], 0
        if pending:
            yield "".join(pending)

    async def _fetch_session_for_install(self, sid):
        # Install the SQL execution projection only when the Redis head can
        # be reconciled with that archive revision.
        fetch = getattr(self._archive, "_fetch_session_for_install", None)
        previous_deferred = self._deferred_run_events.get(sid)
        if previous_deferred is None and sid in self._indexed_revision_boundaries:
            previous_deferred = frozenset()
        # A local reader may already have selected a materialized Run ledger
        # before a revision refresh. Keep those ledgers resident on refresh.
        if callable(fetch) and (sid not in self._loaded_session_ids or previous_deferred is not None):
            header = await self._read_hot_header(self._session_key(sid), include_archive=True)
            # A timeout acquiring the restore guard must not start a second
            # unbounded full replay through the optional hot-view fallback.
            if (not header and previous_deferred is None
                    and not await self._redis.sismember(self._key("resident"), sid)):
                async with self._guard("cold:" + sid, "cold_session_restore"), self._cold_slots:
                    # A different instance may have seeded Redis while we waited.
                    header = await self._read_hot_header(self._session_key(sid), include_archive=True)
                    if not header and not await self._redis.sismember(self._key("resident"), sid):
                        installed = await self._install_cold_archive(sid, fetch)
                        if installed is not None:
                            return installed
                        header = await self._read_hot_header(self._session_key(sid), include_archive=True)
                        if not header:
                            return None
            try:
                for attempt in range(2):
                    try:
                        payload = await self._read_archived_session_for_install(
                            sid, fetch, header, previous_deferred=previous_deferred,
                        )
                        break
                    except _ExecutionProjectionChanged:
                        if attempt:
                            raise
                        header = await self._read_hot_header(self._session_key(sid), include_archive=True)
            except Exception as exc:
                # Redis remains replayable when the optional archive
                # projection is missing, stale, or temporarily unavailable.
                LOGGER.debug(
                    "session.redis.archived_install_fallback",
                    "Using the Redis journal after archive projection failed",
                    session_id=sid, error_type=type(exc).__name__,
                )
                payload = None
            if payload is not None:
                self._mark_indexed_revision_boundaries(payload)
                return payload
            return await self._fetch_session(sid, initial_header=header)
        return await self._fetch_session(sid)

    async def _install_cold_archive(self, sid, fetch):
        cold_fetch = fetch
        if self._archive_base_writes_enabled():
            cold_fetch = getattr(self._archive, "_fetch_execution_session_for_install", fetch)
        payload = await cold_fetch(sid)
        if payload is not None:
            installed = await self._seed_archived_session(sid, payload)
            if installed is payload:
                self._mark_indexed_revision_boundaries(payload)
                # The legacy wire baseline included these receipts.
                # They can be fetched from SQL for this local cache.
                deferred = payload.get("_deferred_run_events", ())
                if (
                    deferred and not payload.get("_deferred_command_receipts")
                    and callable(getattr(self._archive, "_read_run_command_receipts", None))
                ):
                    historical = set(deferred)
                    payload["command_results"] = [
                        row for row in payload["command_results"] if row["run_id"] not in historical
                    ]
                    payload["_deferred_command_receipts"] = True
            return installed
        return None

    def _mark_indexed_revision_boundaries(self, payload):
        if callable(getattr(self._archive, "_query_revision_sequence", None)):
            payload["_indexed_revision_boundaries"] = True

    @staticmethod
    def _retain_revision_head(session):
        head = session.revision
        positions = session.revision_sequences
        session.revision_sequences = {
            revision: positions[revision] for revision in (0, head) if revision in positions
        }

    def _install_session_locked(self, payload, *, prepared=None):
        super()._install_session_locked(payload, prepared=prepared)
        sid = payload["sessions"][0]["session_id"]
        self._active_run_ids[sid] = {
            row["run_id"] for row in payload["runs"] if row["state"] not in TERMINAL_RUN_STATES
        }
        self._start_lookup_scopes[sid] = {row[:3] for row in self._persisted_start_keys.pop(sid)}
        deferred = self._deferred_run_events.get(sid, ())
        self._materialized_run_ids[sid] = {
            row["run_id"] for row in payload["runs"] if row["run_id"] not in deferred
        }
        if payload.get("_archived_serial_prefix"):
            self._archived_serial_prefix[sid] = payload["_archived_serial_prefix"]
            self._deferred_run_events.setdefault(sid, frozenset())
        if payload.get("_indexed_revision_boundaries"):
            self._indexed_revision_boundaries.add(sid)
            self._retain_revision_head(self._sessions[sid])

    def _forget_persisted_session(self, session_id):
        super()._forget_persisted_session(session_id)
        self._active_run_ids.pop(session_id, None)
        self._start_lookup_scopes.pop(session_id, None)
        self._materialized_run_ids.pop(session_id, None)
        self._pending_ledger_release.pop(session_id, None)
        self._archived_serial_prefix.pop(session_id, None)
        self._indexed_revision_boundaries.discard(session_id)

    def _installed_run_sequences(self, payload):
        # Redis publishes event boundaries from the changed journal rows. Only
        # direct SQL writers need a cache of all persisted event positions.
        return {}

    async def _expand_serial_prefix_locked(self, sid):
        """For aggregate operations restore metadata without fetching all event ledgers."""
        if sid not in self._archived_serial_prefix:
            return

        acknowledged = None

        async def read_metadata(session_id):
            nonlocal acknowledged
            header = await self._read_hot_header(self._session_key(session_id), include_archive=True)
            payload = await self._read_archived_session_for_install(
                session_id, self._archive._fetch_session_for_install, header,
                previous_deferred=self._deferred_run_events.get(session_id, ()), full_metadata=True,
            )
            if payload is None or payload["sessions"][0]["revision"] != self._sessions[session_id].revision:
                raise self._conflict("session.revision_conflict", "Session changed during history read")
            self._mark_indexed_revision_boundaries(payload)
            if header.get("archived_revision") == header.get("revision"):
                acknowledged = payload["sessions"][0]["revision"]
            return payload

        await self._reload_session_from_storage_locked(sid, fetch=read_metadata)
        # A full-history API may transiently need all Run rows. Do not leave
        # them in the execution cache after its reader releases the Session.
        if acknowledged is not None:
            self._pending_ledger_release[sid] = acknowledged

    async def _materialize_session_history_locked(self, session_id, *, run_id=None):
        if run_id is None:
            await self._expand_serial_prefix_locked(session_id)
        deferred = self._deferred_run_events.get(session_id, frozenset())
        await super()._materialize_session_history_locked(session_id, run_id=run_id)
        if run_id is None:
            self._materialized_run_ids.setdefault(session_id, set()).update(deferred)
        elif run_id in deferred:
            self._materialized_run_ids.setdefault(session_id, set()).add(run_id)

    async def _release_archived_run_ledgers(self, sid, revision):
        """Release terminal ledgers only after SQL acknowledges this local revision."""
        if not callable(getattr(self._archive, "_read_run_command_receipts", None)):
            return
        async with self._lock:
            self._pending_ledger_release[sid] = revision
            self._release_pending_archived_ledgers_locked()

    def _release_pending_archived_ledgers_locked(self):
        for sid, revision in tuple(self._pending_ledger_release.items()):
            if self._persisted_session_revisions.get(sid) != revision or sid in self._recovery_required:
                self._pending_ledger_release.pop(sid)
                continue
            # Older Sessions may still derive ownership from run.accepted.
            if self._sessions[sid].owner is None:
                self._pending_ledger_release.pop(sid)
                continue
            lock = self._session_locks.get(sid)
            if self._session_cache.users.get(sid) or (lock is not None and lock.locked()):
                continue
            # A fully idle short Session has no sparse execution head. Drop
            # its entire local copy after acknowledgement, including commands,
            # checkpoints and lookup keys. Leave durable and Redis data intact.
            if (sid not in self._archived_serial_prefix
                    and self._sessions[sid].last_sequence < _DEFER_TERMINAL_EVENT_COUNT
                    and not self._active_run_ids.get(sid)):
                ids = self._session_run_ids_locked(sid)
                if all(
                    self._runs[rid].state in TERMINAL_RUN_STATES
                    and not self._subscribers.get(rid)
                    and (rid not in self._execution_resources or self._execution_resources[rid].compute_released)
                    for rid in ids
                ):
                    self._evict_session_locked(sid)
                    continue
            materialized = self._materialized_run_ids.get(sid, set())
            terminal = {rid for rid in materialized if self._runs[rid].state in TERMINAL_RUN_STATES}
            if sid not in self._archived_serial_prefix:
                # A full read can also have installed metadata without ledgers.
                terminal.update(self._deferred_run_events.get(sid, ()))
            retired = {rid for rid in terminal if not self._subscribers.get(rid)}
            if retired == terminal:
                self._pending_ledger_release.pop(sid)
            if not retired:
                continue
            self._session_events[sid] = [
                event for event in self._session_events[sid] if event.run_id not in retired
            ]
            for rid in retired:
                self._run_events[rid] = []
            for key in [key for key in self._command_results if key[0] in retired]:
                del self._command_results[key]
                del self._command_digests[key]
            self._deferred_run_events[sid] = frozenset(retired).union(self._deferred_run_events.get(sid, ()))
            self._deferred_command_receipts.add(sid)
            materialized.difference_update(retired)

            self._release_serial_metadata_locked(sid, revision, retired)

    def _release_serial_metadata_locked(self, sid, revision, retired):
        """Acknowledge only independent, terminal serial rows in a paged Session."""
        if sid not in self._archived_serial_prefix and self._sessions[sid].last_sequence < _DEFER_TERMINAL_EVENT_COUNT:
            return
        candidates = {
            rid for rid in retired
            if self._runs[rid].concurrency_mode == SessionConcurrencyMode.SERIAL
            and self._runs[rid].suspension_id is None
            and (rid not in self._execution_resources or self._execution_resources[rid].compute_released)
            and not self._steer_inbox.get(rid)
        }
        candidates.difference_update(row.run_id for row in self._interactions.values())
        candidates.difference_update(row.run_id for row in self._suspensions.values())
        if not candidates:
            return
        for rid in candidates:
            self._runs.pop(rid)
            self._run_events.pop(rid)
            self._fork_base_events.pop(rid, None)
            self._steer_inbox.pop(rid, None)
            self._stream_previews.pop(rid, None)
            self._preview_sequences.pop(rid, None)
            self._subscribers.pop(rid, None)
            self._execution_resources.pop(rid, None)
        for key in [key for key in self._execution_resource_command_results if key[0] in candidates]:
            self._execution_resource_command_results.pop(key)
            self._execution_resource_command_digests.pop(key, None)
        for key in [key for key, row in self._checkpoints.items() if row.run_id in candidates]:
            self._checkpoints.pop(key)
            self._persisted_locations[sid].discard(("checkpoint_id", key, sid))
        for scope in [key for key, rid in self._start_idempotency.items() if rid in candidates]:
            self._start_idempotency.pop(scope)
            self._start_idempotency_digests.pop(scope)
            tenant, principal_type, principal, key = scope
            self._start_lookup_scopes[sid].discard((tenant or "", _principal_lookup_key(principal_type.value, principal), key))
        self._persisted_locations[sid].difference_update(("run_id", rid, sid) for rid in candidates)
        self._deferred_run_events[sid] = self._deferred_run_events[sid].difference(candidates)
        self._archived_serial_prefix[sid] = revision

    async def _fork_history_events_locked(self, sid, through_sequence):
        if through_sequence == 0:
            return ()
        if sid in self._deferred_run_events:
            key = self._session_key(sid)
            revision, archived, prefix, baseline = await self._redis.hmget(
                key, ("revision", "archived_revision", "archived_prefix", "base_archive"),
            )
            prefix_revision, _, prefix_sequence = (prefix or "").partition(":")
            read = getattr(self._archive, "_query_fork_prefix", None)
            if (
                baseline and revision == str(self._sessions[sid].revision) and archived
                and prefix_revision == archived and prefix_sequence.isdecimal()
                and through_sequence <= int(prefix_sequence) and callable(read)
                and int(revision) - int(archived) <= _MAX_ARCHIVED_LOAD_DELTA_REVISIONS
            ):
                deltas = await self._read_archived_delta_rows(key, int(archived), int(revision))
                if deltas is not None:
                    # The archive can serve a proven prefix while newer
                    # appended events wait for archival. Rewrites need replay.
                    rewrites = any(
                        any(delta.get(op, {}).get("run_events") for op in ("replacements", "map_deletes"))
                        for delta in (json.loads(encoded) for _, encoded in deltas)
                    )
                    if not rewrites:
                        events = await read(
                            sid, through_sequence, minimum_revision=int(archived), maximum_revision=int(revision),
                        )
                        if events is not None:
                            if sid in self._archived_serial_prefix:
                                # Only archived serial Turns are absent locally.
                                return self._canonical_history_events_locked(
                                    sid, through_sequence, events, archived_serial=True,
                                )
                            return self._canonical_history_events_locked(sid, through_sequence, events)
            # A fork owns an undo snapshot of its parent by this point.
            # Read the fallback prefix separately so a failed fork cannot
            # leave partially restored ledgers in the parent's cache.
            snapshot = await self._fetch_session(sid)
            if snapshot is None or snapshot["sessions"][0]["revision"] != self._sessions[sid].revision:
                raise self._conflict("session.revision_conflict", f"Redis Session revision changed for {sid}")
            events = sorted(
                (
                    RuntimeEvent.model_validate(row)
                    for rows in snapshot["run_events"].values()
                    for row in rows
                    if row["session_sequence"] is not None and row["session_sequence"] <= through_sequence
                ),
                key=lambda event: event.session_sequence or 0,
            )
            if len(events) != through_sequence or any(
                event.session_sequence != sequence for sequence, event in enumerate(events, 1)
            ):
                raise self._event_sequence_corrupt("session", sid)
            return self._canonical_history_events_locked(
                sid, through_sequence, events, archived_serial=sid in self._archived_serial_prefix,
            )
        return await super()._fork_history_events_locked(sid, through_sequence)

    async def _dump_session_backup_state_locked(self, session_id):
        if session_id in self._indexed_revision_boundaries:
            return await self.export_session_state(session_id)
        return await super()._dump_session_backup_state_locked(session_id)

    async def _resolve_sequence_at_revision(self, session, revision):
        if (revision not in session.revision_sequences
                and session.session_id in self._indexed_revision_boundaries):
            key = self._session_key(session.session_id)
            archived = await self._redis.hget(key, "archived_revision")
            if archived is not None and revision <= int(archived):
                sequence = await self._archive._query_revision_sequence(session.session_id, revision)
            else:
                encoded = await self._redis.hget(key, f"d:{revision}")
                sequence = None
                if encoded is not None:
                    head, = json.loads(encoded)["upserts"]["sessions"]
                    if head["session_id"] == session.session_id and head["revision"] == revision:
                        sequence = head["revision_sequences"].get(str(revision), head["last_sequence"])
                else:
                    # Archival can compact the acknowledged delta after the
                    # first watermark read. The exact SQL lookup still fences it.
                    sequence = await self._archive._query_revision_sequence(session.session_id, revision)
            if sequence is not None:
                return int(sequence)
        return await super()._resolve_sequence_at_revision(session, revision)

    async def _read_archived_session_for_install(self, sid, fetch, header, *, previous_deferred=None, full_metadata=False):
        key = self._session_key(sid)
        fields = ("revision", "archived_revision", "last_sequence", "commit_id", "deleted")
        before = [header.get(field) for field in fields]
        revision, archived, last_sequence, commit_id, deleted = before
        if (
            revision is None or archived is None or not commit_id or deleted == "1"
            or last_sequence is None
            or (
                "base_archive" not in header
                and int(last_sequence) < min(_LARGE_AGGREGATE_EVENT_COUNT, _DEFER_TERMINAL_EVENT_COUNT)
            )
        ):
            return None
        promote = (
            "base_archive" not in header and "base_revision" in header and revision == archived
            and self._archive_base_writes_enabled() and not full_metadata
        )
        read_execution = fetch
        if ("base_archive" in header or promote) and not full_metadata:
            read_execution = getattr(self._archive, "_fetch_execution_session_for_install", fetch)
        payload = await read_execution(sid)
        if payload is None:
            return None
        base_revision = int(payload["sessions"][0]["revision"])
        if not int(archived) <= base_revision <= int(revision):
            return None
        serial_prefix = payload.pop("_archived_serial_prefix", None)
        mutation_count = int(payload.pop("_mutation_count", 0))
        deferred = set(payload.pop("_deferred_run_events", ()))
        deferred_receipts = payload.pop("_deferred_command_receipts", False)
        if base_revision < int(revision):
            payload = await self._overlay_archived_install(
                key, payload, deferred, base_revision, int(revision), int(last_sequence),
                include_receipts=deferred_receipts,
            )
            if payload is None:
                return None
            mutation_count += int(revision) - base_revision
        if previous_deferred is not None:
            # A reader may already have selected a previously materialized Run.
            # Preserve those ledgers on refresh without loading other history.
            retained = deferred.intersection(self._materialized_run_ids.get(sid, ()))
            if retained:
                boundaries = {
                    row["run_id"]: row["last_run_sequence"] for row in payload["runs"] if row["run_id"] in retained
                }
                histories = await self._archive._read_run_history_at_revision(
                    sid, base_revision, boundaries, include_receipts=deferred_receipts,
                )
                if histories is None:
                    raise _ExecutionProjectionChanged
                existing = {(row["run_id"], row["idempotency_key"]) for row in payload["command_results"]}
                for run_id, (events, receipts) in histories.items():
                    payload["run_events"][run_id] = events
                    payload["command_results"].extend(
                        row for row in receipts if (run_id, row["idempotency_key"]) not in existing
                    )
                deferred.difference_update(histories)
        if payload["sessions"][0]["last_sequence"] != int(last_sequence):
            return None
        if await self._redis.hmget(key, fields) != before:
            raise _ExecutionProjectionChanged
        if promote and serial_prefix:
            # Replace an acknowledged legacy snapshot only after matching
            # both the SQL version and the Redis writer generation.
            if not await self._ack_archive_snapshot(sid, header):
                raise _ExecutionProjectionChanged
        if serial_prefix:
            payload["_archived_serial_prefix"] = serial_prefix
        payload["_mutation_count"] = mutation_count
        if deferred:
            payload["_deferred_run_events"] = list(deferred)
        if deferred and deferred_receipts:
            payload["_deferred_command_receipts"] = True
        return payload

    async def _read_archived_delta_rows(self, key, base_revision, revision):
        revisions = range(base_revision + 1, revision + 1)
        if not revisions:
            return ()
        names = [f"d:{number}" for number in revisions]
        async with self._redis.pipeline(transaction=False) as pipe:
            for name in names:
                pipe.hstrlen(key, name)
            sizes = await pipe.execute()
        if not all(sizes) or sum(sizes) > _MAX_ARCHIVED_LOAD_DELTA_BYTES:
            return None
        encoded = await self._read_hash_fields(key, names)
        if any(value is None for value in encoded):
            return None
        return tuple(zip(revisions, encoded, strict=True))

    async def _overlay_archived_install(
        self, key, payload, deferred, base_revision, revision, last_sequence, *, include_receipts,
    ):
        def decode_rows(rows):
            return ((number, json.loads(value)) for number, value in rows)

        async def finish_rewrites(replay, rows, pending):
            while pending is not None:
                _, boundaries = pending
                histories = await self._archive._read_run_history_at_revision(
                    replay.session_id, base_revision, boundaries, include_receipts=include_receipts,
                )
                if histories is None:
                    raise _ExecutionProjectionChanged
                def apply_rewrite(pending, histories):
                    for run_id, (events, receipts) in histories.items():
                        replay.install_run_history(run_id, events, receipts)
                        deferred.remove(run_id)
                    return self._apply_archived_install_deltas(replay, deferred, rows, pending)
                pending = await asyncio.to_thread(apply_rewrite, pending, histories)
        if revision - base_revision <= _MAX_ARCHIVED_LOAD_DELTA_REVISIONS:
            raw = await self._read_archived_delta_rows(key, base_revision, revision)
            if raw is not None:
                rows = decode_rows(raw)

                def fast_replay(compact):
                    replay = SessionJournalReplay(compact)
                    pending = self._apply_archived_install_deltas(replay, deferred, rows)
                    if pending is None:
                        return replay.finish(revision, last_sequence), None
                    return replay, pending

                result, pending = await asyncio.to_thread(fast_replay, payload)
                if pending is None:
                    return result
                await finish_rewrites(result, rows, pending)
                return await asyncio.to_thread(result.finish, revision, last_sequence)

        replay = await asyncio.to_thread(SessionJournalReplay, payload)
        del payload

        async def apply_page(revisions, names):
            values = await self._read_hash_fields(key, names)
            if any(value is None for value in values):
                return False
            rows = decode_rows(zip(revisions, values, strict=True))
            pending = await asyncio.to_thread(self._apply_archived_install_deltas, replay, deferred, rows)
            await finish_rewrites(replay, rows, pending)
            return True

        # A lagged archive still provides the same execution projection. Apply
        # only the suffix, keeping at most one wire page and one replay state.
        for start in range(base_revision + 1, revision + 1, _ARCHIVED_REPLAY_PAGE_ROWS):
            page = range(start, min(start + _ARCHIVED_REPLAY_PAGE_ROWS, revision + 1))
            names = [f"d:{number}" for number in page]
            async with self._redis.pipeline(transaction=False) as pipe:
                for name in names:
                    pipe.hstrlen(key, name)
                sizes = await pipe.execute()
            if not all(sizes):
                return None
            page_start, used = 0, 0
            for index, size in enumerate(sizes):
                if used and used + size > _MAX_ARCHIVED_LOAD_DELTA_BYTES:
                    if not await apply_page(page[page_start:index], names[page_start:index]):
                        return None
                    page_start, used = index, 0
                used += size
            if not await apply_page(page[page_start:], names[page_start:]):
                return None
        return await asyncio.to_thread(replay.finish, revision, last_sequence)

    @staticmethod
    def _apply_archived_install_deltas(replay, deferred_ids, rows, pending=None):
        if pending is not None:
            row, _ = pending
            replay.apply_rows((row,))
        for number, delta in rows:
            affected = set()
            for operation in ("appends", "replacements", "map_deletes"):
                affected.update(deferred_ids.intersection(delta.get(operation, {}).get("run_events", ())))
            for collection in ("runs", "command_results"):
                affected.update(
                    row[0] for row in delta.get("deletes", {}).get(collection, ()) if row[0] in deferred_ids
                )
            affected.update(
                row["run_id"] for operation in ("upserts", "patches")
                for row in delta.get(operation, {}).get("runs", ())
                if row.get("run_id") in deferred_ids
                and "state" in row and row["state"] not in TERMINAL_RUN_STATES
            )
            if affected:
                return (number, delta), {run_id: replay.run_event_boundary(run_id) for run_id in affected}
            replay.apply_rows(((number, delta),))
        return None

    async def _replay_hot(self, key, *, initial_header=None):
        """Replay immutable delta pages and retry if a compactor replaced their base."""
        for attempt in range(5):
            fields = initial_header if attempt == 0 and initial_header is not None else await self._read_hot_header(key)
            if fields.get("deleted") == "1" or "revision" not in fields:
                return fields, None
            archive_token = fields.get("base_archive")
            if archive_token is None:
                base = await self._read_snapshot_base(key, fields)
            else:
                archive_sid = key.removeprefix(self._session_key(""))
                base = await self._archive._fetch_session(archive_sid)
                if base is None:
                    raise self._storage_error("Redis archive baseline is missing from SQL")
                # SQL loader accounting is not part of the journal schema.
                base = {name: value for name, value in base.items() if name != "_mutation_count"}
                archived_revision = int(base["sessions"][0]["revision"])
                if archived_revision < int(fields["base_revision"]):
                    raise self._storage_error("SQL Session is older than the Redis archive baseline")
                if archived_revision > int(fields["revision"]):
                    continue
            if base is None:
                continue
            replay = await asyncio.to_thread(SessionJournalReplay, base)
            del base
            revision = int(fields["revision"])
            first = replay.revision + 1
            for start in range(first, revision + 1, 8):
                revisions = range(start, min(start + 8, revision + 1))
                rows = await self._read_hash_fields(key, [f"d:{number}" for number in revisions])
                if any(row is None for row in rows):
                    break
                await asyncio.to_thread(replay.apply_rows, zip(revisions, rows, strict=True))
                del rows
            current = await self._redis.hmget(key, ("base_snapshot", "base_revision", "deleted", "base_archive"))
            if replay.revision == revision and current == [
                fields.get("base_snapshot"), fields.get("base_revision"), fields.get("deleted"), archive_token,
            ]:
                return fields, await asyncio.to_thread(replay.finish, revision, int(fields["last_sequence"]))
        raise self._conflict(
            "session.revision_conflict", "Redis Session base changed during loading"
        )

    async def _fetch_session(self, sid, *, initial_header=None):
        fields, payload = await self._replay_hot(self._session_key(sid), initial_header=initial_header)
        if fields:
            return payload
        if await self._redis.sismember(self._key("resident"), sid):
            raise self._storage_error(
                f"Unarchived Redis Session data is missing: {sid}"
            )
        payload = await self._archive._fetch_session(sid)
        if payload is None:
            return None
        return await self._seed_archived_session(sid, payload)

    async def _fetch_sessions(self, session_ids):
        await self._ensure_ready()
        result, absent = {}, []
        for sid in dict.fromkeys(session_ids):
            fields, payload = await self._replay_hot(self._session_key(sid))
            if payload is not None:
                result[sid] = payload
            elif not fields:
                absent.append(sid)
        if absent:
            resident = await self._redis.smismember(self._key("resident"), absent)
            for sid, hot in zip(absent, resident, strict=True):
                if hot:
                    raise self._storage_error(
                        f"Unarchived Redis Session data is missing: {sid}"
                    )
            archived = await self._archive._fetch_sessions(absent)
            for sid, payload in archived.items():
                loaded = await self._seed_archived_session(sid, payload)
                if loaded is not None:
                    result[sid] = loaded
        return result

    def _archive_base_writes_enabled(self):
        # Enable writers only after every worker can read both baseline formats.
        return (
            os.environ.get("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES") == "1"
            and callable(getattr(self._archive, "_fetch_execution_session_for_install", None))
        )

    async def _seed_archived_session(self, sid, payload):
        payload.pop("_mutation_count", None)
        key = self._session_key(sid)
        if self._archive_base_writes_enabled():
            token, parts = uuid.uuid4().hex, None
        elif payload.get("_deferred_run_events"):
            async with aclosing(self._stream_archived_snapshot(sid, payload)) as chunks:
                token, parts = await self._stage_snapshot_chunks(chunks)
        elif _has_large_event_history(payload):
            token, parts = await self._stage_snapshot_chunks(self._archive_snapshot_chunks(payload))
        else:
            encoded = await asyncio.to_thread(_json, payload)
            token, parts = await self._stage_snapshot(encoded)
            del encoded
        snapshot_key = self._key(f"snapshot:{token}") if parts is not None else None
        head, = payload["sessions"]
        states = {row["state"] for row in payload["runs"]}
        quiescent = states.issubset(_STOPPED)
        suspended = RunState.SUSPENDED in states
        intents = []
        if snapshot_key is None:
            for raw in payload["runs"]:
                if raw["state"] not in self._dispatchable_run_states:
                    continue
                run = RunRowSnapshot.model_validate(raw)
                if self._is_dispatchable_run(run):
                    intents.append({
                        "run": self._run_snapshot(run).model_dump(mode="json"),
                        "context": run.request_context.model_dump(mode="json"),
                    })

        async def seed():
            async with self._redis.pipeline() as pipe:
                await cast("RedisSessionCoordination", self)._owned(pipe)
                await pipe.watch(key)
                if snapshot_key is not None:
                    await pipe.watch(snapshot_key)
                    if await pipe.hlen(snapshot_key) != parts:
                        raise self._storage_error("Redis snapshot staging expired before publication")
                if not await pipe.exists(key):
                    baseline = (
                        {"base_snapshot": token, "base_parts": parts}
                        if snapshot_key is not None else {"base_archive": token}
                    )
                    if snapshot_key is None:
                        baseline.update(dispatch_revision=head["revision"], dispatch_intents=_json(intents))
                    pipe.multi()
                    pipe.hset(
                        key,
                        mapping={
                            **baseline,
                            "base_revision": head["revision"],
                            "revision": head["revision"],
                            "last_sequence": head["last_sequence"],
                            "archived_revision": head["revision"],
                            "archived_prefix": f'{head["revision"]}:{head["last_sequence"]}',
                            "activity_revision": head["revision"],
                            "activity_commit": token,
                            "commit_id": token,
                            "session_head": _json([
                                token, head.get("owner"),
                                {field: head.get(field) for field in _SESSION_HEAD_FIELDS},
                            ]),
                            "has_nonterminal": int(not quiescent or suspended),
                            "has_suspended": int(suspended),
                            "quiescent": "1" if quiescent else "0",
                        },
                    )
                    if intents:
                        pipe.sadd(self._key("dispatch_sessions"), sid)
                    if suspended and snapshot_key is None:
                        pipe.sadd(self._key("suspended"), sid)
                    if quiescent:
                        pipe.expire(key, self.retention_seconds)
                        if snapshot_key is not None:
                            pipe.expire(snapshot_key, self.retention_seconds)
                    else:
                        pipe.sadd(self._key("resident"), sid)
                        if snapshot_key is not None:
                            pipe.persist(snapshot_key)
                    await pipe.execute()
                    return True
                return False

        if await self._retry_transaction(seed):
            # SQL already rebuilt and verified this exact revision. A small
            # head read detects a writer that published after our transaction;
            # downloading and parsing our own snapshot would retain both copies.
            revision, commit, deleted = await self._redis.hmget(
                key, ("revision", "commit_id", "deleted")
            )
            if revision == str(head["revision"]) and commit == token and deleted != "1":
                return payload
        elif snapshot_key is not None:
            await self._redis.delete(snapshot_key)
        _, latest = await self._replay_hot(key)
        return latest

    async def _ensure_sessions_loaded(self, session_ids):
        await self._ensure_ready()
        ids = tuple(dict.fromkeys(session_ids))
        uncertain = self._recovery_required.intersection(ids)
        if uncertain:
            async with self._lock:
                for sid in uncertain:
                    if sid in self._sessions:
                        self._evict_session_locked(sid)
            self._recovery_required.difference_update(uncertain)
        await super()._ensure_sessions_loaded(ids)

    async def _ensure_resource_loaded(self, collection, identity_key, identity, **options):
        await self._ensure_ready()
        if self._recovery_required and self._resource_is_loaded(collection, identity):
            resource = getattr(self, f"_{collection}")[identity]
            sid = getattr(resource, "session_id", None)
            if sid is None:
                sid = self._runs[resource.run_id].session_id
            if sid in self._recovery_required:
                await self._ensure_session_loaded(sid)
        await super()._ensure_resource_loaded(collection, identity_key, identity, **options)

    async def _locate_session(self, kind, identity):
        await self._ensure_ready()
        sid = await self._redis.hget(
            self._key("locations"), self._lookup_key((kind, identity))
        )
        return (
            sid
            if sid is not None
            else await self._archive._locate_session(kind, identity)
        )

    async def _read_start_lookup(self, command, context):
        scope = (
            str(context.actor.tenant_id or ""),
            _principal_lookup_key(
                context.actor.principal_type.value, context.actor.principal_id
            ),
            command.idempotency_key,
        )
        sid = await self._redis.hget(self._key("starts"), self._lookup_key(scope))
        if sid is None:
            sid = await self._archive._read_start_lookup(command, context)
        if (
            sid is not None
            and await self._redis.hget(self._session_key(sid), "deleted") == "1"
        ):
            return None
        return sid

    async def _list_descendant_ids(self, sid):
        return await self.list_workspace_descendant_ids([sid])

    async def read_session_views(self, session_ids, **options):
        from functools import partial
        from sagents.v2.runtime.session.read_views import (
            validate_view_ids,
            project_view_state,
            apply_view_delta,
            views_from_payload,
        )
        from sagents.v2.runtime.session.plugins._shared.redis_metadata import (
            read_redis_metadata_batch,
            decode_redis_metadata,
        )

        ids = validate_view_ids(session_ids, options.get("run_ids"))
        await self._ensure_ready()
        result = {}
        missing = ids
        if not missing:
            return result
        fields = await read_redis_metadata_batch(self, missing)
        absent = [sid for sid in missing if not fields.get(sid)]
        if absent:
            resident = await self._redis.smismember(self._key("resident"), absent)
            for sid, hot in zip(absent, resident):
                if hot:
                    raise self._storage_error(
                        f"Unarchived Redis Session data is missing: {sid}"
                    )
        replay_options = {
            key: options[key] for key in ("include_events", "run_ids") if key in options
        }
        for sid, raw in fields.items():
            if not raw or raw.get("deleted") == "1":
                continue
            payload = await asyncio.to_thread(
                decode_redis_metadata,
                raw,
                project=partial(project_view_state, **replay_options),
                apply=partial(apply_view_delta, **replay_options),
            )
            result.update(
                await asyncio.to_thread(views_from_payload, payload, **options)
            )
        if absent:
            result.update(await self._archive.read_session_views(absent, **options))
        return {sid: result[sid] for sid in ids if sid in result}

    async def report_business_events(self, *, start, end, agent_id="", max_runs=10000, max_events=100000):
        from sagents.v2.runtime.session.reporting import replay_session_views

        await self._ensure_ready()
        keys = self._key("resident"), self._key("pending")
        # Session views accept up to 200 IDs. Report archive-only coverage
        # explicitly when the live cohort exceeds that budget.
        counts = await asyncio.gather(*(self._redis.scard(key) for key in keys))
        hot = tuple(sorted(await self._redis.sunion(*keys))) if max(counts) <= 200 else ()
        options = dict(start=start, end=end, agent_id=agent_id, max_runs=max_runs, max_events=max_events)
        if max(counts) > 200 or len(hot) > 200:
            report = await self._archive.report_business_events(**options)
            report.archive_pending = True
            return report
        report = await self._archive.report_business_events(**options, exclude_sessions=hot)
        if not hot:
            return report
        metadata, _ = await self._run_metadata_batch(hot)
        candidates = sorted(
            ((row.session_id, row.run_id) for row in metadata
             if start <= row.created_at.timestamp() < end and (not agent_id or row.agent_id == agent_id)),
            key=lambda item: item[1], reverse=True,
        )
        remaining = 0 if report.events_truncated else max_events - sum(run.event_count for run in report.runs.values())
        live = await replay_session_views(self, candidates, **{**options, "max_events": remaining})
        report.runs.update(live.runs)
        report.cohort_truncated |= live.cohort_truncated or len(report.runs) > max_runs
        if len(report.runs) > max_runs:
            newest = sorted(report.runs, key=lambda key: key[1], reverse=True)[:max_runs]
            report.runs = {key: report.runs[key] for key in newest}
        return report

    async def _run_metadata_batch(self, session_ids, *, backfill_index=False):
        from sagents.v2.runtime.session.run_metadata import metadata_from_payload
        from sagents.v2.runtime.session.plugins._shared.redis_metadata import (
            backfill_run_metadata,
            decode_redis_metadata,
            read_redis_metadata_batch,
        )

        await self._ensure_ready()
        rows, owners = (), {}
        missing = session_ids
        if not missing:
            return rows, owners
        snapshots = await read_redis_metadata_batch(self, missing)
        absent = [sid for sid, fields in snapshots.items() if not fields]
        if absent:
            resident = await self._redis.smismember(self._key("resident"), absent)
            for sid, hot in zip(absent, resident):
                if hot:
                    raise self._storage_error(
                        f"Unarchived Redis Session data is missing: {sid}"
                    )
        cold = []
        result: list[RunMetadata] = list(rows)
        for sid, fields in snapshots.items():
            if fields.get("deleted") == "1":
                continue
            if fields:
                payload = await asyncio.to_thread(decode_redis_metadata, fields)
                if payload is not None:
                    current, heads = await asyncio.to_thread(
                        metadata_from_payload, payload
                    )
                    result.extend(current)
                    owners.update(heads)
                    if backfill_index:
                        await backfill_run_metadata(self, sid, fields, current, heads[sid])
            else:
                cold.append(sid)
        if cold:
            current, heads = await self._archive._run_metadata_batch(cold)
            result.extend(current)
            owners.update(heads)
        return tuple(result), owners

    async def authorized_run_metadata_page(self, session_ids, context, *, after=None, limit=101, agent_id='', states=()):
        from sagents.v2.runtime.session.run_metadata import RunMetadataQueries
        from .redis_metadata import _read_redis_fields_batched, read_authorized_indexed_page

        if not 1 <= limit <= 201 or len(session_ids) > 200:
            raise ValueError('invalid Run metadata page')
        await self._ensure_ready()
        positions = {sid: position for position, sid in enumerate(session_ids)}
        ids = tuple(sorted(positions, key=positions.__getitem__))
        if after is not None:
            ids = ids[ids.index(after[0]):]
        fields = ("revision", "run_metadata_revision", "deleted")
        headers = await _read_redis_fields_batched(
            self, [("hmget", self._session_key(sid), fields) for sid in ids]
        )
        absent = [sid for sid, (revision, _, deleted) in zip(ids, headers, strict=True)
                  if revision is None and deleted != "1"]
        cold = set()
        if absent:
            resident = await self._redis.smismember(self._key("resident"), absent)
            cold = {sid for sid, hot in zip(absent, resident, strict=True) if not hot}
        result = []
        fallback = []

        def cursor_for(sid):
            return after if after is not None and sid == after[0] else None

        async def flush():
            if not fallback:
                return
            options = dict(after=cursor_for(fallback[0]), limit=limit - len(result), agent_id=agent_id, states=states)
            if fallback[0] in cold:
                page = await self._archive.authorized_run_metadata_page(fallback, context, **options)
            else:
                rows, owners = await self._run_metadata_batch(fallback, backfill_index=True)
                page = RunMetadataQueries._authorized_metadata_page(self, fallback, context, rows, owners, **options)
            result.extend(page)
            fallback.clear()

        for sid, (revision, indexed, deleted) in zip(ids, headers, strict=True):
            if deleted == "1":
                continue
            if revision is None or revision != indexed:
                if fallback and ((fallback[0] in cold) != (sid in cold)):
                    await flush()
                    if len(result) == limit:
                        break
                fallback.append(sid)
                continue
            await flush()
            if len(result) == limit:
                break
            rows = await read_authorized_indexed_page(
                self, sid, context, after=cursor_for(sid), limit=limit - len(result),
                agent_id=agent_id, states=states,
            )
            if rows is None:
                fallback.append(sid)
            else:
                result.extend(rows)
            if len(result) == limit:
                break
        await flush()
        return tuple(result)

    async def _activity_batch(self, ids, *, suspended, resident_only):
        from .redis_metadata import _decode_metadata, metadata_index_keys

        field = "has_suspended" if suspended else "has_nonterminal"
        def matches(state):
            return state == RunState.SUSPENDED if suspended else state not in TERMINAL_RUN_STATES

        # Read each revision together with its predicate. Older writers can
        # leave these fields behind while advancing the canonical revision.
        async with self._redis.pipeline(transaction=True) as pipe:
            for sid in ids:
                pipe.hmget(self._session_key(sid), ("revision", "activity_revision", field, "deleted", "commit_id", "activity_commit"))
            pipe.smismember(self._key("resident"), ids)
            pipe.smismember(self._key("suspended"), ids)
            *heads, resident, waiting = await pipe.execute()
        selected = set()
        cold = []
        missing = []
        ambiguous = set()
        for sid, (revision, projected, flag, deleted, commit, indexed_commit), hot, pending in zip(ids, heads, resident, waiting, strict=True):
            if deleted == "1":
                continue
            if pending:
                selected.add(sid)
            elif not hot and (resident_only or revision is None):
                cold.append(sid)
            elif revision and revision == projected and commit and commit == indexed_commit and flag in {"0", "1"}:
                if flag == "1":
                    selected.add(sid)
            else:
                missing.append(sid)
                if revision and revision == projected and commit != indexed_commit:
                    ambiguous.add(sid)
        if missing:
            async with self._redis.pipeline(transaction=True) as pipe:
                for sid in missing:
                    pipe.hmget(self._session_key(sid), ("revision", "run_metadata_revision", "deleted"))
                    pipe.hvals(metadata_index_keys(self, sid)[1])
                results = await pipe.execute()
            legacy = []
            for sid, (revision, indexed, deleted), members in zip(missing, results[::2], results[1::2], strict=True):
                if deleted == "1":
                    continue
                if revision and revision == indexed and members and sid not in ambiguous:
                    if any(matches(_decode_metadata(member).state) for member in members):
                        selected.add(sid)
                else:
                    legacy.append(sid)
            if legacy:
                rows, _ = await self._run_metadata_batch(legacy, backfill_index=True)
                selected.update(row.session_id for row in rows if matches(row.state))
        return selected, cold

    async def _has_nonterminal_batchwise(self, ids, *, resident_only):
        for start in range(0, len(ids), 128):
            active, cold = await self._activity_batch(ids[start:start + 128], suspended=False, resident_only=resident_only)
            if active or (cold and await self._archive.has_nonterminal_sessions(cold)):
                return True
        return False

    async def has_nonterminal_session_trees(self, session_ids):
        ids = sorted(await self._collect_session_tree(session_ids))
        return await self._has_nonterminal_batchwise(ids, resident_only=True)

    async def has_nonterminal_sessions(self, session_ids):
        await self._ensure_ready()
        return await self._has_nonterminal_batchwise(tuple(dict.fromkeys(session_ids)), resident_only=False)

    async def filter_suspended_session_ids(self, session_ids):
        await self._ensure_ready()
        selected = set()
        ids = tuple(session_ids)
        for start in range(0, len(ids), 128):
            hot, cold = await self._activity_batch(ids[start:start + 128], suspended=True, resident_only=True)
            selected.update(hot)
            if cold:
                selected.update(await self._archive.filter_suspended_session_ids(cold))
        return selected

    async def _read_attachment_bytes(self, sid, identity):
        if (sid, identity) in self._attachment_payloads:
            return self._attachment_payloads[(sid, identity)]
        content = await self._redis.hget(self._key(f"attachments:{sid}"), identity)
        return (
            base64.b64decode(content)
            if content is not None
            else await self._archive._read_attachment_bytes(sid, identity)
        )

    async def _read_attachment_batch(self, sid, ids):
        contents = await self._redis.hmget(self._key(f"attachments:{sid}"), ids)
        payloads, archived = {}, []
        for identity, content in zip(ids, contents, strict=True):
            if content is None:
                archived.append(identity)
            else:
                payloads[identity] = base64.b64decode(content)
        if archived:
            loaded = await self._archive._read_attachment_batch(sid, archived)
            payloads.update((key, loaded[key]) for key in archived if key in loaded)
        return payloads

    async def _read_backup_attachment_batch(self, keys):
        by_owner = {}
        for sid, identity in keys:
            by_owner.setdefault(sid, []).append(identity)
        async with self._redis.pipeline(transaction=False) as pipe:
            for sid, ids in by_owner.items():
                pipe.hmget(self._key(f"attachments:{sid}"), ids)
            batches = await pipe.execute()
        payloads, archived = {}, []
        for (sid, ids), contents in zip(by_owner.items(), batches, strict=True):
            for identity, content in zip(ids, contents, strict=True):
                key = (sid, identity)
                if content is None:
                    archived.append(key)
                else:
                    payloads[key] = base64.b64decode(content)
        if archived:
            payloads.update(await self._archive._read_backup_attachment_batch(archived))
        return payloads

    async def get_derived_state(self, sid, namespace, key):
        await self._ensure_session_loaded(sid)
        value = await self._redis.hget(
            self._key(f"derived:{sid}"), self._lookup_key((namespace, key))
        )
        return json.loads(value) if value is not None else None

    async def _delete_storage_locked(self, sid, deleted_session_ids, *, lookups=None):
        # Tombstones make deletion authoritative before SQL is reachable.
        delete_id = uuid.uuid4().hex

        async def write():
            async with self._redis.pipeline() as pipe:
                await cast("RedisSessionCoordination", self)._owned(pipe)
                root_key = self._session_key(sid)
                await pipe.watch(root_key)
                first_deletion = await pipe.hget(root_key, "deleted") != "1"
                pipe.multi()
                if first_deletion and sid in deleted_session_ids:
                    # The root tombstone owns the manifest. Old workers may
                    # overwrite or acknowledge it; readers verify delete_id.
                    pipe.hset(root_key, mapping={
                        "delete_manifest_id": delete_id,
                        "delete_members": _json(list(deleted_session_ids)),
                    })
                for deleted in deleted_session_ids:
                    pipe.hset(
                        self._session_key(deleted),
                        mapping={"deleted": "1", "delete_id": delete_id, "delete_root": sid},
                    )
                    pipe.persist(self._session_key(deleted))
                    pipe.sadd(self._key("pending"), deleted)
                    pipe.sadd(self._key("resident"), deleted)
                    pipe.srem(self._key("suspended"), deleted)
                    locations, starts = lookups[deleted] if lookups is not None else (
                        [self._lookup_key((kind, identity)) for kind, identity, _ in self._persisted_locations.get(deleted, ())],
                        [self._lookup_key(scope) for scope in self._start_lookup_scopes.get(deleted, ())],
                    )
                    if locations:
                        pipe.hdel(self._key("locations"), *locations)
                    if starts:
                        pipe.hdel(self._key("starts"), *starts)
                await pipe.execute()

        try:
            await self._retry_transaction(write)
        except Exception:
            self._recovery_required.update(deleted_session_ids)
            for deleted in deleted_session_ids:
                if (
                    await self._redis.hget(self._session_key(deleted), "delete_id")
                    != delete_id
                ):
                    raise
        self._recovery_required.difference_update(deleted_session_ids)
        for deleted in deleted_session_ids:
            self._forget_persisted_session(deleted)
        self._wake.set()
