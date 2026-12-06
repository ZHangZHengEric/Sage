"""Backend-neutral aggregate replay, installation and eviction."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import contextmanager
from operator import itemgetter
from typing import Any
from weakref import WeakValueDictionary

from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.runtime.session.aggregate import SessionAggregateReplay
from sagents.v2.runtime.session.journal import (
    SessionAggregateSnapshotV2,
    SessionRowSnapshot,
    SessionStateDeltaMutation,
)
from sagents.v2.runtime.session.state import SessionStoreCoordinator
from sagents.v2.runtime.session.write_format import LEGACY_SESSION_WRITES
from sagents.v2.contracts.events import RuntimeEvent
from .cache import IdleSessionCache


DEFAULT_DURABLE_CACHE_BYTES = 1024**3
_LARGE_AGGREGATE_EVENT_COUNT = 16_384
_DEFER_TERMINAL_EVENT_COUNT = 512


def _principal_lookup_key(principal_type: str, principal_id: str) -> str:
    identity = f"{principal_type}\0{principal_id}".encode("utf-8")
    return f"typed:{hashlib.sha256(identity).hexdigest()}"


class SessionStoreCorruptionError(SageV2Error):
    """Raised when a stored Session aggregate cannot be trusted."""


_COMPACT_LISTS = (
    "sessions",
    "runs",
    "start_idempotency",
    "command_results",
    "execution_resources",
    "execution_resource_command_results",
    "checkpoints",
    "suspensions",
    "interactions",
    "interaction_resolutions",
    "session_commit_proposals",
    "session_commit_command_results",
)

_COMPACT_MAPS = ("fork_base_events", "steer_inbox")

_LOCATION_KINDS = (
    ("runs", "run_id"),
    ("checkpoints", "checkpoint_id"),
    ("suspensions", "suspension_id"),
    ("interactions", "interaction_id"),
    ("session_commit_proposals", "proposal_id"),
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _reference_command_events(rows: dict[str, Any]) -> None:
    """Store receipts alongside the canonical Run event table by sequence."""
    if LEGACY_SESSION_WRITES or "command_results" not in rows:
        return
    receipts = []
    for row in rows["command_results"]:
        result = row["result"]
        if result.get("events"):
            referenced = {key: value for key, value in result.items() if key != "events"}
            referenced["event_sequences"] = [event["run_sequence"] for event in result["events"]]
            row = {**row, "result": referenced}
        receipts.append(row)
    rows["command_results"] = receipts


def _has_large_event_history(payload: dict[str, Any]) -> bool:
    return int(payload["sessions"][0]["last_sequence"]) >= _LARGE_AGGREGATE_EVENT_COUNT


def _aggregate_json_parts(payload: dict[str, Any]):
    """Encode an aggregate in wire order without joining its event arrays."""
    def array(rows):
        yield "["
        for position, row in enumerate(rows):
            if position:
                yield ","
            yield _json(row.model_dump(mode="json") if isinstance(row, RuntimeEvent) else row)
        yield "]"

    yield "{"
    for position, (key, data) in enumerate(payload.items()):
        if position:
            yield ","
        yield _json(key) + ":"
        if isinstance(data, (list, tuple)):
            yield from array(data)
        elif key in {"run_events", "fork_base_events", "steer_inbox"}:
            yield "{"
            for index, (run_id, rows) in enumerate(data.items()):
                if index:
                    yield ","
                yield _json(run_id) + ":"
                yield from array(rows)
            yield "}"
        else:
            yield _json(data)
    yield "}"


def _decode_json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        return json.loads(value)
    return value


def install_session_objects(coordinator, prepared):
    # Publish only this Session. Replacing the complete coordinator would
    # invalidate unrelated writers' row references across their DB awaits.
    names = (
        "_sessions",
        "_runs",
        "_run_events",
        "_session_events",
        "_fork_base_events",
        "_start_idempotency",
        "_start_idempotency_digests",
        "_command_results",
        "_command_digests",
        "_execution_resources",
        "_execution_resource_command_results",
        "_execution_resource_command_digests",
        "_checkpoints",
        "_suspensions",
        "_interactions",
        "_interaction_resolutions",
        "_steer_inbox",
        "_session_commit_proposals",
        "_session_commit_command_results",
        "_session_commit_command_digests",
    )
    for name in names:
        if getattr(coordinator, name).keys() & getattr(prepared, name).keys():
            # All collision checks precede publication, leaving live state
            # intact if a stored identity belongs to another Session.
            raise SessionStoreCorruptionError(
                RuntimeErrorInfo(
                    code="session_store.aggregate_duplicate",
                    category=ErrorCategory.CORRUPT_STATE,
                    message=f"duplicate aggregate identities in {name}",
                    safe_to_resume=False,
                )
            )
    for name in names:
        getattr(coordinator, name).update(getattr(prepared, name))


class DurableAggregateCache:
    def __init__(
        self,
        *,
        max_cached_sessions=256,
        max_cached_bytes=DEFAULT_DURABLE_CACHE_BYTES,
        cache_idle_seconds=300,
        **kwargs,
    ):
        self._load_locks = WeakValueDictionary()
        self._loaded_session_ids = set()
        self._deferred_run_events: dict[str, frozenset[str]] = {}
        self._deferred_command_receipts: set[str] = set()
        self._stale_session_ids: set[str] = set()
        self._persisted_run_sequences = {}
        self._persisted_session_runs = {}
        self._persisted_session_revisions = {}
        self._persisted_mutation_counts = {}
        self._persisted_locations = {}
        self._persisted_start_keys = {}
        super().__init__(**kwargs)
        self._session_cache = IdleSessionCache(
            self,
            max_sessions=max_cached_sessions,
            max_bytes=max_cached_bytes,
            idle_seconds=cache_idle_seconds,
        )

    async def _reload_session_from_storage_locked(self, session_id: str, *, fetch=None) -> None:
        # Keep the aggregate installed during I/O. Otherwise lazy readers can
        # install it in the eviction gap and recovery installs it a second time.
        # The caller holds the Session operation lock; replacement of the shared
        # state must also be atomic with respect to other Session loaders.
        payload = await (fetch or self._fetch_session_for_install)(session_id)
        prepared = (
            await asyncio.to_thread(self._prepare_session, payload)
            if payload is not None
            else None
        )
        async with self._lock:
            if session_id in self._sessions:
                self._evict_session_locked(session_id)
            if payload is not None:
                self._install_session_locked(payload, prepared=prepared)

    async def _fetch_session_for_install(self, session_id: str) -> dict[str, Any] | None:
        return await self._fetch_session(session_id)

    def _evict_session_locked(self, session_id: str) -> None:
        run_ids = self._session_run_ids_locked(session_id)
        self._drop_session_objects_locked(session_id)
        self._forget_persisted_session(session_id)
        # SQL owns the durable projection. Releasing its redundant process
        # copy must not call forget_session(), which deletes the durable row.
        self._derived_state = {
            key: value
            for key, value in self._derived_state.items()
            if key[0] != session_id
        }
        lock = self._session_locks.get(session_id)
        if (
            not self._session_cache.users.get(session_id)
            and lock is not None
            and not lock.locked()
        ):
            self._session_locks.pop(session_id, None)
        for run_id in run_ids:
            if not self._subscribers.get(run_id):
                self._subscribers.pop(run_id, None)

    def _forget_persisted_session(self, session_id: str) -> None:
        self._deferred_run_events.pop(session_id, None)
        self._deferred_command_receipts.discard(session_id)
        self._session_cache.forget(session_id)
        self._loaded_session_ids.discard(session_id)
        self._persisted_session_revisions.pop(session_id, None)
        self._persisted_mutation_counts.pop(session_id, None)
        self._persisted_locations.pop(session_id, None)
        self._persisted_start_keys.pop(session_id, None)
        for run_id in self._persisted_session_runs.pop(session_id, set()):
            self._persisted_run_sequences.pop(run_id, None)

    def _remember_persisted_session(
        self,
        session_id: str,
        revision: int,
        run_sequences: dict[str, int],
        location_rows: set[tuple[str, str, str]],
        start_rows: set[tuple[str, ...]],
        mutation_count: int,
    ) -> None:
        previous = self._persisted_session_runs.get(session_id, set())
        for run_id in previous - set(run_sequences):
            self._persisted_run_sequences.pop(run_id, None)
        self._loaded_session_ids.add(session_id)
        self._persisted_session_revisions[session_id] = revision
        self._persisted_mutation_counts[session_id] = mutation_count
        self._persisted_session_runs[session_id] = set(run_sequences)
        self._persisted_run_sequences.update(run_sequences)
        self._persisted_locations[session_id] = location_rows
        self._persisted_start_keys[session_id] = start_rows
        self._session_cache.pin(session_id)
        self._session_cache.evicted_suspended.discard(session_id)

    @staticmethod
    def _prepare_session(
        payload: dict[str, Any],
    ) -> tuple[SessionStoreCoordinator, int]:
        """Validate one isolated aggregate without touching live coordinator rows."""
        session_rows = payload.get("sessions", ())
        if len(session_rows) != 1:
            raise SessionStoreCorruptionError(
                RuntimeErrorInfo(
                    code="session_store.aggregate_corrupt",
                    category=ErrorCategory.CORRUPT_STATE,
                    message="SQL snapshot does not contain exactly one Session",
                    safe_to_resume=False,
                )
            )
        ledgers = payload.get("run_events", {})
        has_typed_events = any(events and isinstance(events[0], RuntimeEvent) for events in ledgers.values())
        if _has_large_event_history(payload) or has_typed_events:
            cache_bytes = 4 * sum(len(part.encode()) for part in _aggregate_json_parts(payload))
            # The loader owns this payload. Replace raw event rows one by
            # one so the coordinator does not retain a JSON object graph
            # for the entire history alongside the validated event models.
            for events in ledgers.values():
                for index, event in enumerate(events):
                    events[index] = RuntimeEvent.model_validate(event)
        else:
            cache_bytes = 4 * len(_json(payload).encode())
        prepared = SessionStoreCoordinator()
        prepared._load_state_locked(
            payload, deferred_run_events=frozenset(payload.get("_deferred_run_events", ())),
            archived_serial_prefix=bool(payload.get("_archived_serial_prefix")),
        )
        return prepared, cache_bytes

    def _install_session_locked(
        self, payload: dict[str, Any], *, prepared=None
    ) -> None:
        prepared, cache_bytes = (
            prepared if prepared is not None else self._prepare_session(payload)
        )
        session_id = payload["sessions"][0]["session_id"]
        install_session_objects(self, prepared)
        deferred = frozenset(payload.get("_deferred_run_events", ()))
        if deferred:
            self._deferred_run_events[session_id] = deferred
        if payload.get("_deferred_command_receipts"):
            self._deferred_command_receipts.add(session_id)
        self._remember_persisted_session(
            session_id,
            int(payload["sessions"][0]["revision"]),
            self._installed_run_sequences(payload),
            self._location_rows(session_id, payload),
            self._start_key_rows(session_id, payload),
            int(payload.get("_mutation_count", 0)),
        )
        self._session_cache.touch(session_id, size=cache_bytes)

    def _installed_run_sequences(self, payload):
        return {row["run_id"]: int(row["last_run_sequence"]) for row in payload.get("runs", ())}

    @staticmethod
    def _compact_state(state: dict[str, Any]) -> dict[str, Any]:
        compact = {"session_format_version": state["session_format_version"]}
        # The SQL writer and archive immediately serialize this projection.
        # Reuse the source rows so large checkpoints are not duplicated.
        for key in _COMPACT_LISTS:
            compact[key] = state.get(key, [])
        for key in _COMPACT_MAPS:
            compact[key] = state.get(key, {})
        _reference_command_events(compact)
        return compact

    @staticmethod
    def _location_rows(session_id, compact) -> set[tuple[str, str, str]]:
        return {
            (key, str(value.get(key)), session_id)
            for collection, key in _LOCATION_KINDS
            for value in compact.get(collection, ())
            if value.get(key)
        }

    def _location_rows_after_mutation(self, session_id, mutation):
        current = self._persisted_locations.get(session_id, set()).copy()
        for collection, key in _LOCATION_KINDS:
            for identity in mutation["deletes"].get(collection, ()):
                current.discard((key, str(identity[0]), session_id))
            for row in mutation["upserts"].get(collection, ()):
                if row.get(key):
                    current.add((key, str(row[key]), session_id))
        return current

    @staticmethod
    def _start_key_rows(session_id, compact) -> set[tuple[str, ...]]:
        return {
            (
                str(entry.get("tenant_id") or ""),
                _principal_lookup_key(
                    str(entry.get("principal_type") or ""),
                    str(entry["principal_id"]),
                ),
                str(entry["idempotency_key"]),
                session_id,
                str(entry["run_id"]),
                str(entry["request_digest"]),
            )
            for entry in compact.get("start_idempotency", ())
        }

    def _start_rows_after_mutation(self, session_id, mutation):
        current = {
            row[:3]: row for row in self._persisted_start_keys.get(session_id, set())
        }
        for tenant_id, principal_type, principal_id, key in mutation["deletes"].get(
            "start_idempotency", ()
        ):
            lookup = (
                str(tenant_id or ""),
                _principal_lookup_key(str(principal_type or ""), str(principal_id)),
                str(key),
            )
            current.pop(lookup, None)
        for row in self._start_key_rows(
            session_id,
            {"start_idempotency": mutation["upserts"].get("start_idempotency", ())},
        ):
            current[row[:3]] = row
        return set(current.values())

    @staticmethod
    def _replay_mutations(compact, mutation_rows, revision, last_sequence):
        replay = SessionJournalReplay(compact)
        replay.apply_rows(mutation_rows)
        return replay.finish(revision, last_sequence)

    @staticmethod
    def _decode_event_rows(event_rows):
        run_events: dict[str, list[dict[str, Any]]] = {}
        # MySQL filesort can exhaust sort_buffer_size on a single large JSON
        # event. Order row references by the durable key in this decode worker.
        for run_id, _, event in sorted(event_rows, key=itemgetter(0, 1)):
            run_events.setdefault(run_id, []).append(_decode_json(event))
        return run_events



@contextmanager
def _validate_journal():
    try:
        yield
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionStoreCorruptionError(
            RuntimeErrorInfo(
                code="session_store.aggregate_corrupt",
                category=ErrorCategory.CORRUPT_STATE,
                message=f"Session mutations are invalid: {exc}",
                safe_to_resume=False,
            )
        ) from exc


class SessionJournalReplay:
    def __init__(self, compact):
        with _validate_journal():
            snapshot = SessionAggregateSnapshotV2.model_validate(_decode_json(compact))
            head, = snapshot.sessions
            self._snapshot: SessionAggregateSnapshotV2 | None = snapshot
            self._replay: SessionAggregateReplay | None = None
            self.session_id = head.session_id
            self.revision = head.revision
            self.last_sequence = head.last_sequence
            self.revision_sequences = dict(head.revision_sequences)
            self.revision_sequences.setdefault(str(head.revision), head.last_sequence)
            self.count = 0

    @property
    def replay(self):
        if self._replay is None:
            assert self._snapshot is not None
            self._replay = SessionAggregateReplay(self._snapshot)
            self._snapshot = None
        return self._replay

    def install_run_history(self, run_id, events, receipts):
        self.replay.state["run_events"][run_id] = events
        current = self.replay._index("command_results")
        for row in receipts:
            current.setdefault((run_id, row["idempotency_key"]), row)

    def run_event_boundary(self, run_id):
        return self.replay._index("runs")[(run_id,)]["last_run_sequence"]

    def apply_rows(self, rows):
        with _validate_journal():
            for revision, encoded in rows:
                revision = int(revision)
                if revision != self.revision + 1:
                    raise ValueError("non-contiguous Session mutation revisions")
                delta = dict(_decode_json(encoded))
                head, = delta.get("upserts", {}).get("sessions", ())
                head = SessionRowSnapshot.model_validate(head)
                if head.revision != revision or head.session_id != self.session_id:
                    raise ValueError("Session mutation has an invalid head")
                self.replay.apply(SessionStateDeltaMutation(**delta))
                self.revision_sequences.update(head.revision_sequences)
                # Legacy checkpoint-only mutations may omit the map entry.
                # The validated head provides the exact boundary for this row.
                self.revision_sequences.setdefault(str(revision), head.last_sequence)
                self.revision = revision
                self.last_sequence = head.last_sequence
                self.count += 1

    def finish(self, revision, last_sequence):
        with _validate_journal():
            if self.revision != revision or self.last_sequence != last_sequence:
                raise ValueError("Session head disagrees with its mutations")
            # Fully compacted Sessions have no journal suffix. The validated
            # snapshot can be emitted directly without building replay maps.
            snapshot = self._snapshot if self._replay is None else self._replay.finish().snapshot
            assert snapshot is not None
            state = snapshot.model_dump(mode="json")
            head, = state["sessions"]
            if (head["session_id"], head["revision"], head["last_sequence"]) != (
                self.session_id, revision, last_sequence,
            ):
                raise ValueError("Replayed Session head disagrees with its mutations")
            head["revision_sequences"] = self.revision_sequences
            return state
