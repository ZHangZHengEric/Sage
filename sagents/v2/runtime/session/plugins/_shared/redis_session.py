"""SQL-independent multi-instance coordination for Redis Session stores."""

from __future__ import annotations

import asyncio
from bisect import bisect_left
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
import hashlib
import json
import time
import uuid
from operator import attrgetter

from sagents.v2.contracts.checkpoint import Checkpoint
from sagents.v2.contracts.common import new_id
from sagents.v2.contracts.events import (
    EventDurability,
    EventSource,
    EventSourceType,
    ProtocolEventData,
    RuntimeEvent,
)
from sagents.v2.contracts.errors import ErrorCategory, SageV2Error
from sagents.v2.contracts.principals import ActorRef
from sagents.v2.runtime.distributed.redis_coordination import (
    RedisGuard,
    active_worker_fence,
    coordination_error,
)
from sagents.v2.runtime.observability.logs import get_logger

from sagents.v2.contracts.run_state import RunState, SessionConcurrencyMode, SessionSnapshot, TERMINAL_RUN_STATES
from sagents.v2.runtime.session.contracts import RunRecoveryState, SessionEventPage
from sagents.v2.runtime.session.journal import RunRowSnapshot

from .aggregate import _json
import sagents.v2.runtime.session.plugins._shared.archive_history_index as archive_history_index
from .cache import IndexedReadChanged, cached_indexed_read, cached_session_operation
from .loading import DurableSessionLoading


_PREVIEW_HEADER = ("epoch", "sequence", "indexed_sequence")
_COMPLETION_TYPES = {"message.completed", "reasoning.completed", "item.completed"}
_RUN_SEQUENCE = attrgetter("run_sequence")
_MAX_RECOVERY_DELTA_REVISIONS = 128


class RedisSessionCoordination:
    def __init__(
        self,
        *args,
        coordination_ttl_seconds=30,
        coordination_wait_seconds=10,
        event_poll_seconds=0.1,
        max_preview_events=2048,
        preview_retention_seconds=300,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        if (
            min(coordination_ttl_seconds, coordination_wait_seconds, event_poll_seconds)
            <= 0
        ):
            raise ValueError(
                "Distributed coordination and event intervals must be positive"
            )
        self.coordination_ttl_seconds = coordination_ttl_seconds
        self.coordination_wait_seconds = coordination_wait_seconds
        self._durable_polls = {}
        self._edge_watch = None
        self._edge_lock = asyncio.Lock()
        self.event_poll_seconds = event_poll_seconds
        if min(max_preview_events, preview_retention_seconds) < 1:
            raise ValueError("Preview bounds must be positive")
        self.max_preview_events, self.preview_retention_seconds = (
            max_preview_events,
            preview_retention_seconds,
        )
        self._guards: ContextVar[tuple[RedisGuard, ...]] = ContextVar(
            "distributed_session_guards", default=()
        )
        self._publication_epoch: ContextVar[str | None] = ContextVar(
            "distributed_preview_epoch", default=None
        )
        self._backup_restores = ContextVar(
            "redis_explicit_backup_restores", default=frozenset()
        )

    @property
    def capabilities(self):
        return {
            **super().capabilities,
            "multi_process_writes": True,
            "cross_process_subscribe": True,
            "atomic_worker_fence": True,
        }

    async def _ensure_ready(self):
        if self._closed:
            raise self._storage_error("Redis SessionStore is closed")
        if self._redis_ready:
            return
        async with self._redis_init_lock:
            if self._redis_ready:
                return
            if self._redis is None:
                from redis.asyncio import Redis

                self._redis = Redis.from_url(
                    self.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=5,
                    socket_timeout=5,
                )
            await self._redis.ping()
            memory = await self._redis.info("memory")
            persistence = await self._redis.info("persistence")
            if memory.get("maxmemory_policy") != "noeviction" or not persistence.get(
                "aof_enabled"
            ):
                raise self._storage_error(
                    "Redis execution state requires noeviction and AOF persistence"
                )
            self._redis_ready = True
            self._worker = asyncio.create_task(self._archive_loop())

    @asynccontextmanager
    async def _guard(self, identity, operation="session_operation"):
        await self._ensure_ready()
        key = self._key("guard:" + identity)
        if any(guard.key == key for guard in self._guards.get()):
            yield
            return
        async with RedisGuard(
            self._redis,
            key,
            ttl_seconds=self.coordination_ttl_seconds,
            wait_seconds=self.coordination_wait_seconds,
            operation=self._session_cache.operation_name or operation,
            identity=identity,
        ) as guard:
            token = self._guards.set((*self._guards.get(), guard))
            try:
                yield
            finally:
                self._guards.reset(token)

    async def _owned(self, pipe, *write_keys):
        fences = self._guards.get()
        worker = active_worker_fence.get()
        if worker is not None:
            if worker.redis_url != self.redis_url:
                raise coordination_error(
                    "Scheduler and SessionStore must share the same Redis URL"
                )
            fences = (*fences, worker)
        keys = tuple(fence.key for fence in fences)
        if keys or write_keys:
            await pipe.watch(*keys, *write_keys)
        if keys and await pipe.mget(keys) != [fence.token for fence in fences]:
            raise coordination_error("Distributed mutation ownership expired or was replaced")

    @asynccontextmanager
    async def _session_operation(self, *session_ids, **options):
        async with AsyncExitStack() as stack:
            for sid in sorted(set(session_ids)):
                await stack.enter_async_context(self._guard("session:" + sid))
            async with super()._session_operation(*session_ids, **options):
                yield

    async def _prepare_session_access(self, session_id):
        await self._ensure_ready()
        revision, deleted = await self._redis.hmget(
            self._session_key(session_id), "revision", "deleted"
        )
        local = self._persisted_session_revisions.get(session_id)
        if (
            session_id in self._recovery_required
            or deleted == "1"
            or revision != (str(local) if local is not None else None)
        ):
            await self._reload_session_from_storage_locked(session_id)
            self._recovery_required.discard(session_id)
        if session_id in self._archived_serial_prefix and self._session_cache.operation_name in {
            "list_session_runs", "delete_session", "restore_session_backup", "publish_session_commit",
        }:
            await self._expand_serial_prefix_locked(session_id)
        if deleted == "1" and session_id not in self._backup_restores.get():
            raise self._not_found("session.not_found", session_id)

    @asynccontextmanager
    async def _run_session_read(self, run_id):
        try:
            async with super()._run_session_read(run_id):
                yield
        except SageV2Error as exc:
            if exc.info.code == "session.not_found":
                raise self._not_found("run.not_found", run_id) from exc
            raise

    @asynccontextmanager
    async def _watch_archive_read(self, sid):
        """Validate a read-only SQL snapshot without serializing Session writers.

        WATCH also detects delete/restore at the same revision. Both positive
        results and authorization/not-found errors belong to this generation.
        """
        from redis.exceptions import WatchError

        await self._ensure_ready()
        key = self._session_key(sid)
        async with self._redis.pipeline() as pipe:
            await pipe.watch(key)
            try:
                yield pipe
            except SageV2Error as exc:
                error = exc
            else:
                error = None
            pipe.multi()
            pipe.exists(key)
            try:
                await pipe.execute()
            except WatchError as exc:
                raise IndexedReadChanged(coordination_error(
                    "Session changed during archive read", code="runtime.coordination_busy", retryable=True,
                ).info) from exc
            if error is not None:
                raise error

    @asynccontextmanager
    async def _indexed_reader(self, identity_key, identity, *, through_sequence=None):
        # The SQL archive is authoritative only after Redis acknowledges the
        # same version, or when no Redis execution state remains.
        if not callable(getattr(self._archive, "_query_get_run", None)):
            yield None
            return
        sid = identity if identity_key == "session_id" else await self._locate_session(identity_key, identity)
        if sid is None:
            yield None
            return
        async with self._watch_archive_read(sid) as pipe:
            names = ("revision", "archived_revision", "deleted")
            if through_sequence is not None:
                names += ("archived_prefix",)
            revision, archived, deleted, *prefix = await pipe.hmget(self._session_key(sid), names)
            if deleted == "1":
                if identity_key == "session_id":
                    yield None
                    return
                code = "run.not_found" if identity_key == "run_id" else f"{identity_key}.not_found"
                raise self._not_found(code, identity)
            if revision is None:
                eligible = not await pipe.sismember(self._key("resident"), sid)
            else:
                eligible = revision == archived
                if (not eligible and identity_key == "run_id" and sid in self._archived_serial_prefix
                        and identity not in self._runs and revision == str(self._persisted_session_revisions.get(sid))
                        and archived and int(archived) >= self._archived_serial_prefix[sid]):
                    # The local overlay contains every Run created since this
                    # serial prefix. Its older immutable Runs remain in SQL.
                    eligible = True
                if not eligible and through_sequence is not None and archived is not None:
                    saved_revision, _, saved_sequence = (prefix[0] or "").partition(":")
                    if saved_revision == archived and saved_sequence.isdecimal():
                        eligible = int(saved_sequence) >= through_sequence
                    else:
                        # Writers of the old format leave only the revision.
                        covers_prefix = getattr(self._archive, "_query_has_session_event_prefix", None)
                        if callable(covers_prefix):
                            try:
                                eligible = await covers_prefix(sid, int(archived), through_sequence)
                            except Exception:
                                eligible = False
            if eligible:
                yield self._archive
                return
        yield None

    def _indexed_context_reader(self, session_id, through_sequence):
        return self._indexed_reader("session_id", session_id, through_sequence=through_sequence)

    @cached_session_operation
    async def read_recent_context_window(self, session_id, *, through_sequence, max_turns, max_bytes):
        query = getattr(self._archive, "_query_recent_context_window", None)
        if not callable(query):
            return None
        await self._ensure_ready()
        key = self._session_key(session_id)
        fields = ("revision", "archived_revision", "deleted", "archived_prefix", "commit_id")
        # The SQL snapshot and Redis suffix are immutable for this generation.
        # Never pin a writer's distributed guard while reading a legacy journal.
        head = await self._redis.hmget(key, fields)
        revision, archived, deleted, prefix, commit = head
        if deleted == "1":
            return None
        if revision is None or not commit:
            verified, result = await self._read_archived_command(
                session_id, query, through_sequence, max_turns, max_bytes,
            )
            return result if verified else None
        if not archived:
            return None
        options = {}
        if (session_id in self._loaded_session_ids and session_id not in self._deferred_run_events
                and revision == str(self._persisted_session_revisions.get(session_id))
                and self._sessions[session_id].last_sequence < 512):
            # A tiny conversation may have thousands of large checkpoint
            # mutations. Its complete local roster avoids scanning those JSONs.
            ids = self._session_run_ids_locked(session_id)
            if all(self._runs[rid].concurrency_mode == SessionConcurrencyMode.SERIAL for rid in ids):
                options["resident_serial_ids"] = ids
        if revision == archived:
            result = await query(session_id, through_sequence, max_turns, max_bytes, **options)
        else:
            result = await self._recent_window_with_suffix(
                session_id, key, query, through_sequence, max_turns, max_bytes, revision, archived, prefix, options,
            )
        current = await self._redis.hmget(key, ("revision", "deleted", "commit_id"))
        if tuple(current) != (revision, deleted, commit):
            return None
        return result

    async def _recent_window_with_suffix(
        self, session_id, key, query, through_sequence, max_turns, max_bytes, revision, archived, prefix, options,
    ):
        prefix_revision, _, prefix_sequence = (prefix or "").partition(":")
        if prefix_revision != archived or not prefix_sequence.isdecimal():
            return None
        archived_end = int(prefix_sequence)
        if through_sequence <= archived_end:
            return await query(session_id, through_sequence, max_turns, max_bytes, **options)
        if int(revision) - int(archived) > _MAX_RECOVERY_DELTA_REVISIONS:
            return None
        rows = await self._read_archived_delta_rows(key, int(archived), int(revision))
        if rows is None:
            return None
        suffix = self._recent_context_suffix(rows, archived_end, through_sequence)
        if suffix is None:
            return None
        groups, events, spanning_run = suffix
        turn_limit = max_turns
        selected, used = set(), 0
        for run_id, _, _, size, _ in groups:
            if (max_turns is not None and len(selected) >= max_turns) or used + size > max_bytes:
                # Still verify the archived prefix permits a serial window.
                max_turns, max_bytes = 0, 0
                break
            selected.add(run_id)
            used += size
        else:
            max_turns = None if max_turns is None else max_turns - len(selected)
            max_bytes -= used
            if max_turns is not None and spanning_run in selected:
                max_turns += 1
        base = await query(session_id, archived_end, max_turns, max_bytes, **options)
        if base is None:
            return None
        archived_events, archived_ids = base
        retained = archived_ids | selected
        if turn_limit is not None and len(retained) > turn_limit:
            # The shared Run had no visible item in the archive. Discard
            # the extra older Run allowed when budgeting its shared slot.
            retained -= {archived_events[0].run_id}
        return (*(
            event for event in archived_events if event.run_id in retained
        ), *(
            RuntimeEvent.model_validate(row) for row in events if row["run_id"] in selected
        )), retained

    async def iter_serial_memory_pages(self, sid, *, through_sequence, page_size, after_sequence=0):
        """Join an immutable SQL prefix to a bounded, append-only Redis suffix."""
        read = getattr(self._archive, "_serial_context_pages", None)
        key = self._session_key(sid)
        fields = ("revision", "archived_revision", "archived_prefix", "commit_id", "deleted")
        head = await self._redis.hmget(key, fields)
        revision, archived, prefix, commit, deleted = head
        saved, _, sequence = (prefix or "").partition(":")
        if (not callable(read) or not commit or deleted == "1" or not revision or not archived
                or saved != archived or not sequence.isdecimal()
                or not 0 <= int(revision) - int(archived) <= _MAX_RECOVERY_DELTA_REVISIONS):
            yield None
            return
        end = min(int(sequence), through_sequence)
        rows = await self._read_archived_delta_rows(key, int(archived), int(revision))
        suffix = self._recent_context_suffix(rows, end, through_sequence) if rows is not None else None
        if suffix is None:
            yield None
            return
        options = {"after_sequence": after_sequence} if after_sequence else {}
        async with aclosing(read(sid, int(archived), int(revision), end, page_size, **options)) as pages:
            first = await anext(pages, ())
            # Archival alone may advance the watermark without changing
            # the captured prefix or the associated Redis mutations.
            current = await self._redis.hmget(key, ("revision", "commit_id", "deleted"))
            if first is None or tuple(current) != (revision, commit, deleted):
                yield None
                return
            if first:
                yield first
            async for page in pages:
                yield page
        if suffix[1]:
            yield tuple(RuntimeEvent.model_validate(event) for event in suffix[1]
                        if event["session_sequence"] > after_sequence)

    @staticmethod
    def _recent_context_suffix(rows, archived_end, through_sequence):
        index = {"serial": True, "turns": {}}
        suffix, accepted, next_sequence = [], set(), archived_end + 1
        for _, encoded in rows:
            delta = json.loads(encoded)
            if (any(delta.get(op, {}).get("run_events") for op in ("replacements", "map_deletes"))
                    or any(run["concurrency_mode"] != SessionConcurrencyMode.SERIAL
                           for run in delta["upserts"].get("runs", ()))):
                return None
            for batch in delta.get("appends", {}).get("run_events", {}).values():
                for event in batch:
                    sequence = event.get("session_sequence")
                    if sequence is None or not archived_end < sequence <= through_sequence:
                        continue
                    if sequence != next_sequence:
                        return None
                    next_sequence += 1
                    if event["type"] == "run.accepted":
                        accepted.add(event["run_id"])
                    data = event["data"]
                    if (event["type"] in {"run.cancelled", "continuation.decided"}
                            or data["kind"] == "item" and data["operation"] in {"completed", "snapshot"}):
                        archive_history_index.add_event(index, event, len(_json(event).encode("utf-8")))
                        suffix.append(event)
        groups = archive_history_index.groups_at(index, through_sequence)
        if (next_sequence != through_sequence + 1 or groups is None
                or any(developer for _, _, _, _, developer in groups)):
            return None
        spanning = [run_id for run_id, *_ in groups if run_id not in accepted]
        if spanning and spanning != [groups[-1][0]]:
            return None
        return groups, suffix, spanning[0] if spanning else None

    @cached_indexed_read
    async def read_indexed_session_page(
        self, session_id, context, *, after_sequence=None, before_sequence=None, limit,
    ):
        query = getattr(self._archive, "_query_session_event_page", None)
        if not callable(query):
            return None
        key = self._session_key(session_id)
        async with self._watch_archive_read(session_id) as pipe:
            revision, archived, deleted, prefix, sequence = await pipe.hmget(
                key, ("revision", "archived_revision", "deleted", "archived_prefix", "last_sequence"),
            )
            if deleted == "1":
                return None
            if revision == archived:
                if revision is None and await pipe.sismember(self._key("resident"), session_id):
                    return None
                return await query(session_id, context=context, after_sequence=after_sequence,
                                   before_sequence=before_sequence, limit=limit)
            prefix_revision, _, prefix_sequence = (prefix or "").partition(":")
            if not archived or prefix_revision != archived or not prefix_sequence.isdecimal() or sequence is None:
                return None
            total, archived_end = int(sequence), int(prefix_sequence)
            end = min(total, before_sequence - 1) if before_sequence is not None else total
            start = max(0, end - limit) if after_sequence is None else after_sequence
            end = min(end, start + limit)
            # The SQL read also performs the authorization check when the
            # requested events are all in the Redis suffix.
            page = await query(session_id, context=context, after_sequence=start,
                               before_sequence=min(end, archived_end) + 1, limit=limit)
            if page is None or len(page.events) != max(0, min(end, archived_end) - start):
                return None
            if end <= max(start, archived_end):
                return SessionEventPage(page.events, total, start)
            if int(revision) - int(archived) > _MAX_RECOVERY_DELTA_REVISIONS:
                return None
            rows = await self._read_archived_delta_rows(key, int(archived), int(revision))
            if rows is None:
                return None
            suffix = {}
            for _, encoded in rows:
                delta = json.loads(encoded)
                if any(delta.get(operation, {}).get("run_events")
                       for operation in ("replacements", "map_deletes")):
                    return None
                for events in delta.get("appends", {}).get("run_events", {}).values():
                    for event in events:
                        event_sequence = event.get("session_sequence")
                        if event_sequence is not None and max(start, archived_end) < event_sequence <= end:
                            suffix[event_sequence] = event
            if len(suffix) != end - max(start, archived_end):
                return None
            return SessionEventPage(
                (*page.events, *(RuntimeEvent.model_validate(suffix[n]) for n in sorted(suffix))), total, start,
            )

    async def _read_archived_command(self, session_id, query, *args, archived_run_id=None):
        """Use SQL only while its acknowledged Redis generation remains current."""
        if query is None:
            return False, None
        key = self._session_key(session_id)
        try:
            async with self._watch_archive_read(session_id) as pipe:
                revision, archived, deleted = await pipe.hmget(key, ("revision", "archived_revision", "deleted"))
                if deleted == "1":
                    return False, None
                if revision != archived:
                    # A newer local overlay contains every Run admitted after
                    # the sparse prefix. WATCH fences restore/delete during SQL.
                    prefix = self._archived_serial_prefix.get(session_id)
                    if (archived_run_id is None or prefix is None or not archived
                            or int(archived) < prefix or archived_run_id in self._runs
                            or revision != str(self._persisted_session_revisions.get(session_id))):
                        return False, None
                if revision is None and await pipe.sismember(self._key("resident"), session_id):
                    return False, None
                return True, await query(session_id, *args)
        except IndexedReadChanged:
            return False, None

    def committed_memory_events(self, run_id):
        """Snapshot only a small, already-persisted serial Run without taking a reader lease."""
        run = self._runs.get(run_id)
        if (run is None or run.state not in TERMINAL_RUN_STATES
                or run.concurrency_mode != SessionConcurrencyMode.SERIAL
                or not 0 < run.last_run_sequence <= 128):
            return None
        session = self._sessions.get(run.session_id)
        events = self._run_events.get(run_id)
        if (session is None or session.revision != self._persisted_session_revisions.get(run.session_id)
                or not events or len(events) != run.last_run_sequence
                or any(e.session_sequence != i or e.run_id != run_id
                       for i, e in enumerate(events, run.base_session_sequence + 1))):
            return None
        return (run.session_id, session.created_at.isoformat(), run.base_session_sequence,
                events[-1].session_sequence, tuple(events))

    async def memory_session_created_at(self, sid):
        """Identify the session generation without installing an evicted execution cache."""
        revision, deleted, commit, raw = await self._redis.hmget(
            self._session_key(sid), ("revision", "deleted", "commit_id", "session_head"),
        )
        if not raw or not commit or deleted == "1":
            return None
        generation, _, values = json.loads(raw)
        head = SessionSnapshot.model_validate(values)
        if generation == commit and head.session_id == sid and str(head.revision) == revision:
            return head.created_at.isoformat()
        return None

    async def get_authorized_session_head(self, session_id, context):
        """Read a cold coordinator's public head without installing its history."""
        if session_id in self._loaded_session_ids:
            return None
        await self._ensure_ready()
        revision, deleted, commit_id, encoded = await self._redis.hmget(
            self._session_key(session_id), ("revision", "deleted", "commit_id", "session_head"),
        )
        return self._decode_authorized_head(session_id, context, revision, deleted, commit_id, encoded)

    async def cached_authorized_sequences(self, session_contexts):
        """Batch polling hints only. Missing or stale Redis heads require a durable read."""
        await self._ensure_ready()
        async with self._redis.pipeline(transaction=False) as pipe:
            for sid in session_contexts:
                pipe.hmget(self._session_key(sid), ("revision", "deleted", "commit_id", "session_head"))
            rows = await pipe.execute()
        result = {}
        for (sid, context), row in zip(session_contexts.items(), rows, strict=True):
            head = self._decode_authorized_head(sid, context, *row)
            if head is not None:
                result[sid] = head.last_sequence
        return result

    def _decode_authorized_head(self, session_id, context, revision, deleted, commit_id, encoded):
        if deleted == "1" or not encoded or not commit_id:
            return None
        try:
            generation, owner, values = json.loads(encoded)
            head = SessionSnapshot.model_validate(values)
            actor = ActorRef.model_validate(owner) if owner is not None else None
        except (TypeError, ValueError):
            return None
        if (generation != commit_id or actor is None or head.session_id != session_id
                or str(head.revision) != revision):
            return None
        self._authorize_session_owner(actor, context)
        return head

    @cached_session_operation
    async def get_run_context(self, run_id):
        if not self._resource_is_loaded("runs", run_id):
            query = getattr(self._archive, "_query_run_context_in_session", None)
            if query is not None and (sid := await self._locate_session("run_id", run_id)) is not None:
                verified, context = await self._read_archived_command(
                    sid, query, run_id, archived_run_id=run_id,
                )
                if verified:
                    return context
        return await super().get_run_context(run_id)

    @cached_session_operation
    async def find_start_run(self, session_id, idempotency_key, context):
        if session_id in self._archived_serial_prefix:
            async with self._session_read(session_id):
                actor = context.actor
                scope = (actor.tenant_id, actor.principal_type, actor.principal_id, idempotency_key)
                if scope not in self._start_idempotency and session_id in self._archived_serial_prefix:
                    handled, result = await self._archive._query_find_start_run(session_id, idempotency_key, context)
                    if handled:
                        return result
                    await self._expand_serial_prefix_locked(session_id)
        return await super().find_start_run(session_id, idempotency_key, context)

    async def _find_indexed_start_run(self, session_id, idempotency_key, context):
        verified, lookup = await self._read_archived_command(
            session_id, getattr(self._archive, "_query_find_start_run", None), idempotency_key, context,
        )
        return lookup if verified else (False, None)

    @cached_session_operation
    async def latest_authorized_session_command(self, session_id, context):
        from sagents.v2.runtime.session.state import SessionStoreCoordinator

        verified, command = await self._read_archived_command(
            session_id, getattr(self._archive, "latest_authorized_session_command", None), context,
        )
        if verified:
            return command
        await self._ensure_session_loaded(session_id)
        if session_id in self._archived_serial_prefix:
            async with self._session_read(session_id):
                self._authorize_session_actor_locked(session_id, context)
                prefix = self._archived_serial_prefix.get(session_id)
                if prefix is not None:
                    newest = max(
                        (row for row in self._runs.values() if row.session_id == session_id),
                        key=lambda row: (row.accepted_session_revision, row.created_at, row.run_id),
                        default=None,
                    )
                    if newest is not None and newest.accepted_session_revision > prefix:
                        return newest.start_command
                    await self._expand_serial_prefix_locked(session_id)
        return await SessionStoreCoordinator.latest_authorized_session_command(self, session_id, context)

    @cached_indexed_read
    async def read_interrupted_run_recovery_state(self, run_id):
        if self._resource_is_loaded("runs", run_id):
            return None
        read_base = getattr(self._archive, "_query_recovery_base", None)
        if not callable(read_base):
            return await super().read_interrupted_run_recovery_state(run_id)
        await self._ensure_ready()
        sid = await self._locate_session("run_id", run_id)
        if sid is None:
            return None
        key = self._session_key(sid)
        async with self._watch_archive_read(sid) as pipe:
            revision, archived, deleted = await pipe.hmget(
                key, ("revision", "archived_revision", "deleted"),
            )
            if deleted == "1":
                raise self._not_found("run.not_found", run_id)
            if revision is None:
                if await pipe.sismember(self._key("resident"), sid):
                    return None
                return await self._archive._query_interrupted_run_recovery_state(run_id)
            if revision == archived:
                return await self._archive._query_interrupted_run_recovery_state(run_id)
            if archived is None or int(revision) - int(archived) > _MAX_RECOVERY_DELTA_REVISIONS:
                return None
            try:
                base = await read_base(sid, run_id)
            except Exception:
                return None
            if base is None:
                return None
            base_revision, row, checkpoint = base
            if not int(archived) <= base_revision <= int(revision):
                return None
            deltas = await self._read_archived_delta_rows(key, base_revision, int(revision))
            if deltas is None:
                return None
            try:
                for _, encoded in deltas:
                    row, checkpoint = self._overlay_run_recovery_delta(run_id, row, checkpoint, json.loads(encoded))
                if row is None:
                    return None
                head = RunRowSnapshot.model_validate(row)
            except (KeyError, TypeError, ValueError):
                # Keep the canonical replay path responsible for reporting
                # corrupt or unsupported old delta formats.
                return None
            if (head.session_id, head.run_id) != (sid, run_id):
                return None
            run = self._run_snapshot(head)
            if run.state not in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
                return RunRecoveryState(run)
            if head.start_command is None or run.checkpoint_id != (checkpoint.checkpoint_id if checkpoint else None):
                return None
            return RunRecoveryState(run, head.start_command, checkpoint)

    @staticmethod
    def _overlay_run_recovery_delta(run_id, row, checkpoint, delta):
        upserts, patches, deletes = (delta.get(key, {}) for key in ("upserts", "patches", "deletes"))
        if [run_id] in deletes.get("runs", ()):
            row, checkpoint = None, None
        for value in upserts.get("runs", ()):
            if value.get("run_id") == run_id:
                row = value
        for value in patches.get("runs", ()):
            if row is not None and value.get("run_id") == run_id:
                row.update(value)
        if checkpoint and [checkpoint.checkpoint_id] in deletes.get("checkpoints", ()):
            checkpoint = None
        if row is not None:
            for value in upserts.get("checkpoints", ()):
                if (value.get("run_id"), value.get("session_id"), value.get("checkpoint_id")) == (
                    run_id, row["session_id"], row.get("checkpoint_id"),
                ):
                    checkpoint = Checkpoint.model_validate(value)
            if checkpoint:
                for value in patches.get("checkpoints", ()):
                    if value.get("checkpoint_id") == checkpoint.checkpoint_id:
                        checkpoint = Checkpoint.model_validate({**checkpoint.model_dump(), **value})
        return row, checkpoint

    async def create_run(self, command, context):
        scope = (
            context.actor.tenant_id,
            context.actor.principal_type,
            context.actor.principal_id,
            command.idempotency_key,
        )
        identity = hashlib.sha256(_json(scope).encode()).hexdigest()
        async with AsyncExitStack() as stack:
            if (
                command.parent_run_id
                or command.background_of_run_id
                or command.session_concurrency_mode.value == "fork"
            ):
                await stack.enter_async_context(self._guard("topology", "create_run"))
            await stack.enter_async_context(self._guard("start:" + identity, "create_run"))
            # Admission's key is global to the actor, including requests which
            # have not chosen a Session yet. Session revision CAS alone cannot
            # deduplicate two independently generated Session identities.
            lookup = await self._read_start_lookup(command, context)
            previous = self._start_idempotency.get(scope)
            cached = self._runs.get(previous) if previous is not None else None
            if cached is not None:
                try:
                    async with self._session_read(cached.session_id):
                        pass
                except SageV2Error as exc:
                    if exc.info.code != "session.not_found":
                        raise
            if lookup is not None:
                await self._ensure_session_loaded(lookup)
                async with self._guard("session:" + lookup, "start_retry"), self._session_read(lookup):
                    if lookup in self._archived_serial_prefix and scope not in self._start_idempotency:
                        from sagents.v2.runtime.session.contracts import RunCreationResult

                        receipt = await self._archive._archived_start_receipt(
                            lookup, command.idempotency_key, context.actor,
                        )
                        if receipt is not None:
                            digest, handle = receipt
                            self._validate_external_input_roles(command.input, context)
                            self._require_same_idempotent_request(digest, self._digest(command.model_dump(mode="json")))
                            return RunCreationResult(handle=handle, events=(), duplicate=True)
                        await self._expand_serial_prefix_locked(lookup)
            if command.session_id is not None:
                async with self._session_read(command.session_id):
                    if (command.continuation_of_run_id or
                            command.session_concurrency_mode == SessionConcurrencyMode.SNAPSHOT_ISOLATED):
                        await self._expand_serial_prefix_locked(command.session_id)
            return await super().create_run(command, context)

    async def authorize_session_actor(self, session_id, context):
        from sagents.v2.contracts.principals import ActorRef

        await self._ensure_ready()
        revision, indexed, owner, deleted, commit, activity = await self._redis.hmget(
            self._session_key(session_id), ("revision", "run_metadata_revision", "run_metadata_owner", "deleted", "commit_id", "activity_commit"))
        if deleted == "1":
            raise self._not_found("session.not_found", session_id)
        if revision and indexed == revision and commit and commit == activity and owner is not None:
            self._authorize_session_owner(None if owner == "null" else ActorRef.model_validate_json(owner), context)
            return
        if revision is None:
            verified, head = await self._read_archived_command(
                session_id, getattr(self._archive, "archived_cleanup_head", None),
            )
            if verified and head is not None and head[0] is not None:
                self._authorize_session_owner(ActorRef.model_validate(head[0]), context)
                return
        await super().authorize_session_actor(session_id, context)

    async def delete_session(self, session_id, *, context=None, expected_sessions=None):
        async with self._guard("topology", "delete_session"):
            if context is not None or expected_sessions is not None:
                # Conditional deletion needs the canonical tree/owner checks under
                # the existing distributed and local Session operation guards.
                return await super().delete_session(session_id, context=context, expected_sessions=expected_sessions)
            ids = sorted(await self._collect_session_tree((session_id,)))
            if await self._delete_indexed_tree(session_id, ids):
                return
            return await super().delete_session(session_id)

    async def _delete_indexed_tree(self, root, ids):
        from .redis_metadata import _read_redis_fields_batched

        # Use the same Redis-then-local lock order as a Run commit. A
        # restore or admission cannot invalidate these reads before the
        # tombstone transaction. Legacy and externally hosted data continue
        # through the coordinator's full cleanup protocol.
        async with AsyncExitStack() as stack:
            for sid in ids:
                await stack.enter_async_context(self._guard("session:" + sid, "delete_indexed_tree"))
            fields = ("revision", "cleanup_revision", "cleanup_lookups", "deleted", "commit_id", "activity_commit")
            headers = await _read_redis_fields_batched(
                self, [("hmget", self._session_key(sid), fields) for sid in ids])
            lookups = {}
            for sid, (revision, indexed, keys, deleted, commit, activity) in zip(ids, headers, strict=True):
                if deleted == "1" and sid != root:
                    continue
                if revision is None and deleted is None and callable(getattr(self._archive, "archived_cleanup_head", None)):
                    if await self._redis.sismember(self._key("resident"), sid):
                        return False
                    async with self._archive.session_guard(sid):
                        if await self._archive.has_nonterminal_sessions([sid]):
                            return False
                        head = await self._archive.archived_cleanup_head(sid)
                        if head is None or not head[1]:
                            return False
                        lookups[sid] = await self._archive.archived_cleanup_lookups(sid)
                    continue
                if not revision or deleted == "1" or revision != indexed or not keys or not commit or commit != activity:
                    return False
                lookups[sid] = json.loads(keys)
            async with self._lock:
                locks = [self._session_locks.setdefault(sid, asyncio.Lock()) for sid in ids]
            for lock in locks:
                await stack.enter_async_context(lock)
            # Keep both fences until an ambiguous commit and cache invalidation
            # have settled, even if the requesting HTTP connection goes away.
            async def commit():
                await self._delete_storage_locked(root, frozenset(lookups), lookups=lookups)
                async with self._lock:
                    for sid in lookups:
                        if sid in self._sessions:
                            for rid in self._session_run_ids_locked(sid):
                                self._subscribers.pop(rid, None)
                            self._evict_session_locked(sid)
                        self._session_cache.evicted_suspended.discard(sid)
                    self._topology_revision += 1

            task = asyncio.create_task(commit())
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
            task.result()
        async with self._lock:
            for sid, lock in zip(ids, locks, strict=True):
                if self._session_locks.get(sid) is lock and not lock.locked() and not getattr(lock, "_waiters", None) and not self._session_cache.users.get(sid):
                    self._session_locks.pop(sid, None)
        if cancelled:
            raise asyncio.CancelledError
        return True

    async def restore_session_backup(self, backup, *, context):
        # Restoration is an explicit owner-authorized operation. Ordinary stale
        # mutations must continue to reject a permanent deletion tombstone.
        saved = deepcopy(backup)
        entries = [
            self._validate_backup_entry(entry, context)
            for entry in (saved, *saved.get("descendants", ()))
        ]
        from types import SimpleNamespace
        from sagents.v2.contracts.principals import ActorRef, RequestContext

        ids = sorted({entry[0] for entry in entries})
        starts = {}
        for sid, _, probe, _ in entries:
            for scope in probe._start_idempotency:
                identity = hashlib.sha256(_json(scope).encode()).hexdigest()
                starts[identity] = (sid, scope)
        async with self._guard("topology", "restore_session_backup"), AsyncExitStack() as stack:
            # Admission acquires start guards before Session guards. Restoration
            # follows the same order and cannot overwrite a concurrently reused
            # global start key from an otherwise unrelated Session.
            for identity in sorted(starts):
                await stack.enter_async_context(self._guard("start:" + identity, "restore_session_backup"))
            for sid in ids:
                await stack.enter_async_context(self._guard("session:" + sid, "restore_session_backup"))
            for sid, scope in starts.values():
                tenant_id, principal_type, principal_id, key = scope
                actor = ActorRef(
                    principal_id=principal_id,
                    principal_type=principal_type,
                    tenant_id=tenant_id,
                )
                existing = await self._read_start_lookup(
                    SimpleNamespace(idempotency_key=key), RequestContext(actor=actor)
                )
                if existing is not None and existing != sid:
                    raise self._attachment_error(
                        "session.backup_conflict",
                        "Backup start identities conflict with destination state.",
                    )
            deleted = set()
            for sid in ids:
                if await self._redis.hget(self._session_key(sid), "deleted") == "1":
                    # Retire the old SQL generation while its session lock is
                    # held. This also fences a delayed archive from before delete.
                    async with self._archive.session_guard(sid):
                        await self._archive.delete_archived_sessions((sid,))
                    deleted.add(sid)
            token = self._backup_restores.set(frozenset(deleted))
            try:
                return await super().restore_session_backup(saved, context=context)
            finally:
                self._backup_restores.reset(token)

    async def _load_backup_destinations(self, ordered):
        # Recovery and tombstone handling run through the guarded point reads.
        from sagents.v2.runtime.session.attachments import SessionAttachmentMixin

        await SessionAttachmentMixin._load_backup_destinations(self, ordered)

    async def _ensure_session_loaded(self, sid, *, missing_ok=False):
        # Refresh only under the local Session lock, never evict a mutation
        # which another task on this instance is still publishing.
        await DurableSessionLoading._ensure_session_loaded(
            self, sid, missing_ok=missing_ok
        )

    async def list_background_delivery_sessions(self):
        await self._ensure_ready()
        return tuple(sorted(await self._redis.smembers(self._key("background_delivery"))))

    async def mark_background_delivery_settled(self, session_id):
        await self._redis.srem(self._key("background_delivery"), session_id)

    async def list_dispatchable_runs(self):
        from redis.exceptions import ResponseError
        from sagents.v2.contracts.principals import RequestContext
        from sagents.v2.contracts.run_state import RunSnapshot
        from sagents.v2.runtime.session.contracts import DispatchableRun
        from .redis_metadata import _read_redis_fields_batched

        await self._ensure_ready()
        candidates = sorted(await self._redis.sunion(
            self._key("resident"), self._key("dispatch_sessions"),
        ))
        heads = await _read_redis_fields_batched(self, [
            ("hmget", self._session_key(sid), ("revision", "dispatch_revision", "dispatch_intents", "deleted"))
            for sid in candidates
        ], raise_on_error=False)
        intents = []
        for sid, fields in zip(candidates, heads, strict=True):
            if isinstance(fields, ResponseError):
                if "WRONGTYPE" not in str(fields):
                    raise fields
                get_logger(__name__).warning("scheduler.recovery.session_unreadable",
                    "Isolated unreadable Session during recovery", session_id=sid)
                continue
            revision, indexed, encoded, deleted = fields
            if deleted == "1":
                continue
            if revision is None:
                # A stale index must never make an older SQL checkpoint executable.
                get_logger(__name__).warning("scheduler.recovery.session_missing",
                    "Recovery intent has no hot Session", session_id=sid)
                continue
            if indexed == revision and encoded is not None:
                try:
                    decoded = json.loads(encoded)
                    if not isinstance(decoded, list):
                        raise ValueError("dispatch index must be a list")
                    indexed_intents = tuple(
                        DispatchableRun(run=RunSnapshot.model_validate(row["run"]),
                                        context=RequestContext.model_validate(row["context"]))
                        for row in decoded
                    )
                    if any(intent.run.session_id != sid for intent in indexed_intents):
                        raise ValueError("dispatch index references another Session")
                except (ValueError, TypeError, KeyError):
                    get_logger(__name__).warning("scheduler.recovery.index_invalid",
                        "Reading authoritative Session after invalid recovery index", session_id=sid)
                else:
                    intents.extend(indexed_intents)
                    continue
            try:
                await self.get_session(sid)
                async with self._session_read(sid):
                    intents.extend(
                        DispatchableRun(run=self._run_snapshot(row), context=row.request_context)
                        for rid in self._session_run_ids_locked(sid)
                        if (row := self._runs[rid]).request_context is not None
                        and self._is_dispatchable_run(row)
                    )
            except SageV2Error as exc:
                if exc.info.code == "session.not_found":
                    continue
                if (exc.info.code != "session.revision_conflict"
                        and exc.info.category not in {ErrorCategory.CORRUPT_STATE, ErrorCategory.UNSUPPORTED_SCHEMA}):
                    raise
                get_logger(__name__).warning("scheduler.recovery.session_unreadable",
                    "Isolated unreadable Session during recovery", session_id=sid, error_code=exc.info.code)
            except (ValueError, TypeError, KeyError):
                get_logger(__name__).warning("scheduler.recovery.session_unreadable",
                    "Isolated unreadable Session during recovery", session_id=sid)
        return tuple(sorted(intents, key=lambda intent: (intent.run.created_at, intent.run.run_id)))

    async def has_nonterminal_runs(self):
        from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES

        await self._ensure_ready()
        resident, suspended = await asyncio.gather(
            self._redis.smembers(self._key("resident")),
            self._redis.smembers(self._key("suspended")),
        )
        rows, _ = await self._run_metadata_batch(tuple(set(resident) | set(suspended)))
        return any(row.state not in TERMINAL_RUN_STATES for row in rows)

    async def _ensure_resource_loaded(self, collection, identity_key, identity, **options):
        try:
            await super()._ensure_resource_loaded(collection, identity_key, identity, **options)
        except SageV2Error as exc:
            if exc.info.code == "session.not_found":
                kind = {
                    "runs": "run",
                    "checkpoints": "checkpoint",
                    "suspensions": "suspension",
                    "interactions": "interaction",
                    "session_commit_proposals": "session.commit_proposal",
                }[collection]
                raise self._not_found(kind + ".not_found", identity) from exc
            raise

    async def get_derived_state(self, sid, namespace, key):
        await self._ensure_ready()
        # Check the head and read its derived value in the same Redis snapshot.
        # Only cold Sessions require the normal archive lookup and restoration.
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hmget(self._session_key(sid), ("revision", "deleted"))
            pipe.hget(self._key(f"derived:{sid}"), self._lookup_key((namespace, key)))
            (revision, deleted), encoded = await pipe.execute()
        if deleted == "1":
            raise self._not_found("session.not_found", sid)
        if revision is not None:
            return json.loads(encoded) if encoded is not None else None
        await self.get_session(sid)
        return await super().get_derived_state(sid, namespace, key)

    async def _write_derived(self, sid, namespace, key, value, *, delete=False):
        await self._ensure_session_loaded(sid)
        async with self._session_operation(sid):

            async def write():
                async with self._redis.pipeline() as pipe:
                    await self._owned(pipe)
                    pipe.multi()
                    if delete:
                        pipe.hdel(
                            self._key(f"derived:{sid}"),
                            self._lookup_key((namespace, key)),
                        )
                    else:
                        pipe.hset(
                            self._key(f"derived:{sid}"),
                            self._lookup_key((namespace, key)),
                            _json(value),
                        )
                    await pipe.execute()

            await self._retry_transaction(write)

    async def put_derived_state(self, sid, namespace, key, value):
        await self._write_derived(sid, namespace, key, value)

    async def delete_derived_state(self, sid, namespace, key):
        await self._write_derived(sid, namespace, key, None, delete=True)

    async def forget_session(self, sid):
        from sagents.v2.runtime.session.state import SessionStoreCoordinator

        await self._ensure_session_loaded(sid)
        async with self._session_operation(sid):
            await SessionStoreCoordinator.forget_session(self, sid)

            async def write():
                async with self._redis.pipeline() as pipe:
                    await self._owned(pipe)
                    pipe.multi()
                    pipe.delete(self._key(f"derived:{sid}"))
                    await pipe.execute()

            await self._retry_transaction(write)

    async def _archive_session(self, sid):
        started = time.monotonic()
        # Claim SQL serialization under the mutation guard, preserving the lock
        # order used by restoration. Capture the revision under that guard,
        # then read immutable delta fields without blocking live Run commits.
        key = self._session_key(sid)
        async with AsyncExitStack() as archive_stack:
            async with self._guard("session:" + sid, "archive_session"):
                if not await self._redis.sismember(self._key("pending"), sid):
                    return
                await archive_stack.enter_async_context(self._archive.session_guard(sid))
                fields = await self._read_hot_header(key)
                if "revision" not in fields and fields.get("deleted") != "1":
                    raise self._storage_error(f"Pending Redis Session data is missing: {sid}")
            get_logger(__name__).info(
                "session.archive.snapshot_captured", "已确定会话归档版本，释放创作状态锁后写入 SQL",
                session_id=sid, revision=fields.get("revision"),
            )
            await self._write_archive_snapshot(sid, fields)
        # Release SQL before taking Redis again, so a concurrent restore which
        # owns Redis and waits for SQL cannot deadlock with acknowledgement.
        async with self._guard("session:" + sid, "archive_session"):
            acknowledged = await self._ack_archive_snapshot(sid, fields)
            current = await self._read_hot_header(key)
            if current.get("deleted") == "1":
                await self._redis.persist(key)
            elif acknowledged and "base_archive" in current and current.get("revision") == fields["revision"]:
                await self._release_archived_run_ledgers(sid, int(current["revision"]))
            compaction = await self._read_compaction_input(key, fields) if current == fields else None
        if compaction is not None:
            # Decode and stage outside the mutation guard. Publication checks the
            # base generation and retains deltas committed after this snapshot.
            await self._compact_hot(sid, compaction)
        get_logger(__name__).info(
            "session.archive.finished", "会话后台归档完成", session_id=sid,
            revision=fields.get("revision"),
            duration_ms=round((time.monotonic() - started) * 1000, 3),
        )

    def _preview_epoch_for_run(self, run_id):
        return self._publication_epoch.get() or self._preview_epoch

    @cached_session_operation
    async def publish_stream_preview(self, *, run_id, **options):
        # Only the immutable Session identity is needed to take the guard.
        # The publication below reloads and authorizes the Run under that guard.
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        session_id = self._runs[run_id].session_id
        async with self._guard("session:" + session_id, "publish_stream_preview"):
            key = self._key("previews:" + run_id)
            index = self._key("preview-events:" + run_id)
            epoch, stored, indexed = await self._redis.hmget(key, _PREVIEW_HEADER)
            rebuild = not epoch or stored != indexed
            migrated = {}
            if rebuild and epoch:
                legacy = await self._redis.hget(key, "events")
                migrated = {
                    _json(row): row["preview_sequence"]
                    for row in json.loads(legacy or "[]")
                    if row.get("preview_epoch") == epoch
                }
            epoch = epoch or uuid.uuid4().hex
            self._preview_sequences[run_id] = int(stored or 0)
            self._stream_previews[run_id] = []
            token = self._publication_epoch.set(epoch)
            try:
                result = await super().publish_stream_preview(run_id=run_id, **options)
            finally:
                self._publication_epoch.reset(token)
            events = self._stream_previews.pop(run_id, ())
            if not events:
                return result
            sequence = events[-1].preview_sequence
            rows = {
                **migrated,
                **{event.model_dump_json(): event.preview_sequence for event in events[-self.max_preview_events:]},
            }

            async def write():
                async with self._redis.pipeline() as pipe:
                    await self._owned(pipe)
                    pipe.multi()
                    if rebuild:
                        pipe.delete(index)
                    pipe.zadd(index, rows)
                    pipe.zremrangebyrank(index, 0, -self.max_preview_events - 1)
                    pipe.hset(key, mapping={"epoch": epoch, "sequence": sequence, "indexed_sequence": sequence})
                    pipe.hdel(key, "events")
                    pipe.expire(index, self.preview_retention_seconds)
                    pipe.expire(key, self.preview_retention_seconds)
                    await pipe.execute()

            await self._retry_transaction(write)
            return result

    async def _read_preview_page(self, run_id, after, *, epoch=None, follow_epoch=False):
        key = self._key("previews:" + run_id)
        index = self._key("preview-events:" + run_id)
        for _ in range(4):
            head = await self._redis.hmget(key, _PREVIEW_HEADER)
            current, sequence, indexed = head
            lower = 0 if follow_epoch and current != epoch else after
            if not current or int(sequence or 0) <= lower:
                return current, ()
            use_index = sequence == indexed
            # Fetch the range and its generation atomically. A concurrent
            # writer can advance the tail, but can't mix epochs with this page.
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.hmget(key, _PREVIEW_HEADER)
                if use_index:
                    pipe.zrangebyscore(index, f"({lower}", "+inf")
                else:
                    pipe.hget(key, "events")  # compatibility with pre-index producers
                verified, rows = await pipe.execute()
            actual_epoch, actual_sequence, actual_index = verified
            if actual_epoch != current or (actual_sequence == actual_index) != use_index:
                continue
            if use_index:
                events = tuple(RuntimeEvent.model_validate_json(row) for row in rows)
            else:
                events = tuple(
                    RuntimeEvent.model_validate(row) for row in json.loads(rows or "[]")
                    if row.get("preview_epoch") == current and (row.get("preview_sequence") or 0) > lower
                )
            return current, events
        # Next poll can retry after concurrent epoch changes settle. Preserve
        # the caller's watermark rather than announcing an unverified gap.
        return epoch, ()

    async def _completed_preview_items(self, run_id, events):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        async with self._run_session_read(run_id):
            if self._runs[run_id].state in TERMINAL_RUN_STATES:
                return None
            # An emitted preview is anchored at the current durable sequence.
            # Only completions at or after the oldest such anchor supersede it.
            history = self._run_events[run_id]
            start = bisect_left(history, min(event.run_sequence for event in events), key=_RUN_SEQUENCE)
            candidates = {event.item_id for event in events}
            return {
                event.item_id for event in history[start:]
                if event.type in _COMPLETION_TYPES and event.item_id in candidates
            }

    async def read_stream_previews(self, run_id, *, after_preview_sequence=0):
        await self._ensure_ready()
        epoch, previews = await self._read_preview_page(run_id, after_preview_sequence)
        if epoch is None:
            await self.get_run(run_id)  # Preserve the missing-Run error without hydrating caught-up readers.
        if not previews:
            return ()
        completed = await self._completed_preview_items(run_id, previews)
        return () if completed is None else tuple(event for event in previews if event.item_id not in completed)

    async def _preview_gap(self, run_id, epoch, previous_sequence, state, run_sequence):
        run = await self.get_run(run_id)
        context = await self.get_run_context(run_id)
        return RuntimeEvent(
            event_id=new_id("event"),
            type="stream.gap",
            occurred_at=self._clock(),
            durability=EventDurability.REPLAY_BUFFERED,
            session_id=run.session_id,
            run_id=run_id,
            run_sequence=run_sequence,
            preview_sequence=max(previous_sequence, 1),
            preview_epoch=epoch,
            actor=context.actor,
            source=EventSource(source_type=EventSourceType.PROTOCOL),
            data=ProtocolEventData(
                state=state,
                from_sequence=previous_sequence,
                to_sequence=previous_sequence,
                partial_items={},
            ),
        )

    async def read_indexed_run_events(self, run_id, session_id, *, after_sequence=0, limit=None):
        """Read the recent committed range; the ledger is the fallback for any gap."""
        from redis.exceptions import ResponseError
        from .redis_persistence import _EVENT_TAIL_ROWS

        if after_sequence < 0 or (limit is not None and limit < 1):
            raise ValueError("invalid event page")
        await self._ensure_ready()
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.hmget(self._session_key(session_id), ("revision", "event_index_revision",
                    "event_index_epoch", "deleted", self._event_head_field(run_id)))
                pipe.zrangebyscore(self._durable_event_tail(run_id), f"({after_sequence}", "+inf",
                                  start=0, num=min(limit or _EVENT_TAIL_ROWS, _EVENT_TAIL_ROWS))
                header, rows = await pipe.execute()
        except ResponseError as exc:
            if "WRONGTYPE" not in str(exc):
                raise
        else:
            revision, indexed, epoch, deleted, head = header
            if deleted == "1":
                raise self._not_found("run.not_found", run_id)
            if revision is not None and indexed == revision and epoch and head:
                stored_epoch, _, offset = head.partition(":")
                if stored_epoch == epoch and offset.isdecimal():
                    remaining = max(0, int(offset) - after_sequence)
                    count = min(remaining, limit) if limit is not None else remaining
                    if count == 0:
                        return ()
                    if count == len(rows):
                        try:
                            events = tuple(RuntimeEvent.model_validate_json(row) for row in rows)
                        except ValueError:
                            pass
                        else:
                            if all(event.run_id == run_id and event.session_id == session_id
                                   and event.run_sequence == sequence and event.preview_sequence is None
                                   for sequence, event in enumerate(events, after_sequence + 1)):
                                return events
        return await self.read_events(run_id, after_sequence=after_sequence, limit=limit)

    async def subscribe_durable_events(self, cursor, session_id):
        sequence = cursor.run_sequence
        key = (session_id, cursor.run_id)
        group = self._durable_polls.setdefault(key, {"users": 0, "reads": {}})
        group["users"] += 1
        reads = group["reads"]
        try:
            while not self._closed:
                task = reads.get(sequence)
                if task is None:
                    task = asyncio.create_task(self.read_indexed_run_events(
                        cursor.run_id, session_id, after_sequence=sequence, limit=self._subscriber_queue_size))
                    reads[sequence] = task
                    # Concurrent readers join the same page. Retain it for one
                    # polling interval so staggered clients share idle reads.
                    def expire(done, offset=sequence):
                        def discard():
                            if reads.get(offset) is done:
                                reads.pop(offset)
                        if done.cancelled() or done.exception() is not None or done.result():
                            discard()
                        else:
                            asyncio.get_running_loop().call_later(self.event_poll_seconds, discard)
                    task.add_done_callback(expire)
                events = await asyncio.shield(task)
                for event in events:
                    sequence = event.run_sequence
                    yield event
                if len(events) < self._subscriber_queue_size:
                    await asyncio.sleep(self.event_poll_seconds)
        finally:
            group["users"] -= 1
            if not group["users"]:
                self._durable_polls.pop(key, None)
                for task in reads.values():
                    if not task.done():
                        task.cancel()
                reads.clear()

    async def subscribe_events(self, cursor):
        # Canonical events are the replay authority. Polling is deliberately
        # independent of Pub/Sub delivery, reconnects and process-local queues.
        sequence = cursor.run_sequence
        preview_sequence, epoch = cursor.preview_sequence, cursor.preview_epoch
        while not self._closed:
            events = await self.read_events(
                cursor.run_id,
                after_sequence=sequence,
                limit=self._subscriber_queue_size,
            )
            for event in events:
                if event.run_sequence > sequence:
                    sequence = event.run_sequence
                    yield event
            if len(events) >= self._subscriber_queue_size:
                continue  # Drain the durable backlog before live previews.
            current_epoch, previews = await self._read_preview_page(
                cursor.run_id, preview_sequence, epoch=epoch, follow_epoch=True,
            )
            current_epoch = (
                current_epoch
                or "empty-" + hashlib.sha256(self.key_prefix.encode()).hexdigest()[:24]
            )
            completed = await self._completed_preview_items(cursor.run_id, previews) if previews else ()
            if epoch != current_epoch:
                if epoch is not None and preview_sequence and not previews:
                    yield await self._preview_gap(
                        cursor.run_id,
                        current_epoch,
                        preview_sequence,
                        "preview_epoch_changed",
                        sequence,
                    )
                epoch, preview_sequence = current_epoch, 0
            if (
                previews
                and preview_sequence
                and (previews[0].preview_sequence or 0) > preview_sequence + 1
            ):
                yield await self._preview_gap(
                    cursor.run_id,
                    current_epoch,
                    preview_sequence,
                    "preview_buffer_overflow",
                    sequence,
                )
            for event in previews:
                if (
                    event.run_sequence <= sequence
                    and (event.preview_sequence or 0) > preview_sequence
                ):
                    preview_sequence = event.preview_sequence or 0
                    if completed is not None and event.item_id not in completed:
                        yield event
            await asyncio.sleep(self.event_poll_seconds)

    async def close(self):
        if self._closed:
            return
        async with self._edge_lock:
            if self._edge_watch is not None:
                await self._edge_watch.reset()
                self._edge_watch = None
        await self._session_cache.close()
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        if self._redis_ready:
            try:
                await asyncio.wait_for(self.archive_pending(), timeout=5)
            except Exception:
                pass
        if self._redis is not None:
            await self._redis.aclose()
        await self._archive.close()
        self._closed = True
