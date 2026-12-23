"""Compact authoritative per-Session filesystem storage for SAgents v2.

There is deliberately no global Session catalog in this implementation. A
known ``session_id`` opens its directory directly and startup never materializes
all Sessions. Run-only compatibility calls locate and load only their matching
Session. Product-level indexes belong to the embedding application.
"""

from __future__ import annotations

from typing import cast, Any
import asyncio
import errno
import hashlib
import itertools
import json
import os
import shutil
import threading
from contextlib import aclosing, asynccontextmanager
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote

from sagents.v2.contracts.common import new_id
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)
from sagents.v2.contracts.checkpoint import SuspensionReason, SuspensionStatus
from sagents.v2.contracts.interactions import InteractionStatus
from sagents.v2.contracts.run_state import RunState, TERMINAL_RUN_STATES
from sagents.v2.runtime.session.state import SessionStoreCoordinator
from sagents.v2.runtime.session.plugins._shared.aggregate import (
    install_session_objects, SessionStoreCorruptionError as AggregateCorruptionError,
)
from sagents.v2.runtime.session.plugins._shared.cache import IdleSessionCache, cached_session_operation
from sagents.v2.runtime.session.plugins._shared.facade import CoordinatorFacade
from sagents.v2.runtime.session.plugins.filesystem import history
from sagents.v2.runtime.session.plugins.filesystem.layout import (
    SESSION_LAYOUT_FORMAT,
    resolve_session_directory,
)
from sagents.v2.runtime.session.plugins.filesystem.ownership import record_owner
from sagents.v2.runtime.observability.logs import get_logger
from sagents.v2.runtime.session.journal import (
    FILESYSTEM_SESSION_STORE_FORMAT,
    FILESYSTEM_SESSION_STORE_FORMAT_V2,
    FILESYSTEM_SESSION_STORE_FORMAT_V3,
    SessionMutationEnvelope,
    SessionMutationEnvelopeV3,
    SessionAggregateSnapshotV2,
    SessionStateDeltaMutation,
    SessionSnapshotEnvelope,
    SessionSnapshotEnvelopeV2,
    SessionSnapshotEnvelopeV3,
)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows uses msvcrt below.
    fcntl = None  # type: ignore[assignment]

try:
    import importlib
    msvcrt = importlib.import_module("msvcrt")
except ImportError:  # pragma: no cover - POSIX uses fcntl above.
    msvcrt = None  # type: ignore[assignment]


LOGGER = get_logger(__name__)
SESSION_INDEX_FORMAT = "sage.filesystem-session-index/v1"
_TERMINAL_RUN_STATE_VALUES = frozenset(state.value for state in TERMINAL_RUN_STATES)
_DISPATCHABLE_RUN_STATE_VALUES = frozenset(
    {"queued", "running", "suspend_requested", "resuming"}
)
JOURNAL_COMPACT_COMMITS = 256
JOURNAL_COMPACT_BYTES = 8 * 1024 * 1024
_FILE_OPERATION_VALUES = frozenset(
    {"read", "write", "create", "delete", "rename", "list"}
)
_LEGACY_CHECKSUM_PERMUTATION_LIMIT = 10_000


class StoreInUseError(SageV2Error):
    """Raised when another writer already owns the same Store root."""


class SessionStoreCorruptionError(SageV2Error):
    """Raised when authoritative Session state integrity cannot be established."""


class FilesystemManagedSessionHeads:
    async def _direct_child_ids_for_run(self, run_id):
        # The existing canonical topology index includes unloaded Sessions.
        store = cast("_FilesystemSessionState", self)
        async with store._lock:
            row = store._runs.get(run_id)
            sid = row.session_id if row else None
            live = {key: value.parent_session_id for key, value in store._sessions.items()}
        with store._index_lock:
            if sid is None:
                sid = next((key for key, value in store._session_index.items() if run_id in value['run_ids']), None)
            parents = {key: value.get('parent_session_id') for key, value in store._session_index.items()}
        if sid is None:
            raise store._not_found('run.not_found', run_id)
        parents.update(live)
        return [key for key, parent in parents.items() if parent == sid]



class _FilesystemSessionState(FilesystemManagedSessionHeads, SessionStoreCoordinator):
    """Single-host persistence adapter around the state coordinator.

    Runtime semantics live in :class:`SessionStoreCoordinator`; this subclass
    implements only the durability hooks. This is the central invariant that
    prevents the file and in-memory implementations from acquiring different
    CAS, idempotency, checkpoint, or interaction behavior.  A checksummed
    ``state.json`` is a compact base. Revision-contiguous, checksummed deltas are
    appended to ``journal.jsonl`` and periodically compacted, keeping streaming
    writes proportional to the newly committed data.
    """

    format_version = FILESYSTEM_SESSION_STORE_FORMAT

    def __init__(
        self,
        root: str | Path,
        *,
        durable_stream_deltas: bool = False,
        max_cached_sessions: int = 256,
        max_cached_bytes: int = 256 * 1024**2,
        cache_idle_seconds: float = 300,
        evict_manually_paused_sessions: bool = False,
        **kwargs: Any,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.sessions_root = self.root / "sessions"
        self.control_root = self.root / ".session-store"
        self.idempotency_root = self.control_root / "idempotency" / "start"
        self.locations_root = self.control_root / "locations"
        self.index_root = self.control_root / "session-index"
        self.transactions_root = self.control_root / "transactions"
        self.trash_root = self.control_root / "trash"
        self._durable_stream_deltas = durable_stream_deltas
        self._filesystem_lock = threading.RLock()
        self._history_build_lock = threading.Lock()
        # Summaries of every persisted Session, keyed by session_id. The writer
        # lock makes this process the only mutator, so an unloaded Session can
        # change only through ``_write_session_state``, which refreshes it.
        self._index_lock = threading.Lock()
        self._session_index: dict[str, dict[str, Any]] = {}
        self._index_paths: dict[str, Path] = {}
        self._index_dirty: set[str] = set()
        self._index_uncertain: set[str] = set()
        self._unreadable_snapshots: list[Path] = []
        self._loaded_session_ids: set[str] = set()
        self._persisted_states: dict[str, dict[str, Any]] = {}
        # A failed write may have reached any point between journal append and
        # the auxiliary indexes.  The next successful write must therefore
        # replace the compact snapshot instead of deriving a delta from an
        # uncertain baseline.
        self._storage_recovery_required: set[str] = set()
        self._legacy_rewrite_required: set[str] = set()
        self._journal_commits: dict[str, int] = {}
        self._storage_locks: dict[str, asyncio.Lock] = {}
        self._load_lock = asyncio.Lock()
        self._closed = False
        self._opened_format = self.format_version
        self._store_metadata: dict[str, Any] = {}
        self._prepare_root()
        self._writer_handle = (self.control_root / ".writer.lock").open("a+b")
        self._acquire_writer_lock()
        try:
            self._upgrade_store_metadata()
            self._recover_transactions()
            self._scan_session_index()
            self._normalize_existing_session_locations()
            super().__init__(**kwargs)
            self._session_cache = IdleSessionCache(
                self, max_sessions=max_cached_sessions, max_bytes=max_cached_bytes,
                idle_seconds=cache_idle_seconds, eligible=self._cache_can_evict,
                allow_suspended=evict_manually_paused_sessions,
            )
        except Exception:
            self._release_writer_lock()
            raise

    @property
    def capabilities(self) -> dict[str, bool | str]:
        return {
            **super().capabilities,
            "durable_across_process_restart": True,
            "storage_format_version": self.format_version,
            "multi_process_writes": False,
            "global_session_index": False,
            "derived_state_authoritative": False,
        }

    async def _commit_storage_locked(self, session_id: str) -> None:
        # Publish immutable bytes before committing their canonical references.
        await self._persist_attachment_files(session_id)
        mutation = self._session_mutation_locked(session_id)
        start_entries = list(mutation.upserts.get("start_idempotency", ()))
        storage_lock = self._storage_locks.setdefault(session_id, asyncio.Lock())
        # The coordinator now owns a per-Session operation lock. Different
        # aggregates may persist concurrently while the same aggregate remains
        # serialized through this storage queue.
        prepared: list[dict[str, Any]] = []
        async with storage_lock:
            durable = self._persisted_states.get(session_id)
            previous = (
                None if (
                    session_id in self._storage_recovery_required
                    or session_id in self._legacy_rewrite_required
                ) else durable
            )
            try:
                state = await asyncio.to_thread(
                    self._persist_session_mutation,
                    session_id,
                    mutation,
                    start_entries,
                    previous,
                    durable,
                    prepared,
                )
            except BaseException:
                self._storage_recovery_required.add(session_id)
                state = prepared[0] if prepared else None
                if state is not None and await asyncio.to_thread(
                    self._recover_and_matches_state, session_id, state
                ):
                    # The canonical snapshot/journal was committed and only a
                    # recoverable auxiliary write failed. Treat the operation
                    # as durable after rebuilding those indexes.
                    self._persisted_states[session_id] = state
                    self._storage_recovery_required.discard(session_id)
                else:
                    # The coordinator operation guard restores only this
                    # Session snapshot; unrelated durable commits stay loaded.
                    raise
            else:
                # This cache describes durable state, not merely the most
                # recently frozen in-memory aggregate. Advancing it before the
                # write succeeds can make the next journal envelope skip a
                # revision after a transient I/O failure.
                self._persisted_states[session_id] = state
                self._storage_recovery_required.discard(session_id)
        self._legacy_rewrite_required.discard(session_id)
        self._loaded_session_ids.add(session_id)
        self._charge_cache(session_id)
        self._forget_attachment_bytes(session_id)

    def _attachment_files(self, session_id):
        from sagents.v2.runtime.artifact.plugins.filesystem import (
            FilesystemArtifactStore,
        )

        state = {"sessions": [self._session_row_payload(self._sessions[session_id])]}
        return FilesystemArtifactStore(
            self._session_dir_for_state(session_id, state) / "attachments"
        )

    async def _persist_attachment_files(self, session_id):
        pending = self._pending_attachments(session_id)
        if not pending:
            return
        store = self._attachment_files(session_id)
        for artifact_id, payload in pending:
            reference = self._sessions[session_id].attachments[artifact_id]

            async def content(data=payload):
                yield data

            await store.put(
                artifact_id=artifact_id,
                media_type=reference.media_type,
                content=content(),
                metadata=reference.metadata,
            )

    async def _read_attachment_bytes(self, session_id, artifact_id):
        if (session_id, artifact_id) in self._attachment_payloads:
            return self._attachment_payloads[(session_id, artifact_id)]
        reference, content = await self._attachment_files(session_id).get(artifact_id)
        if reference != self._sessions[session_id].attachments[artifact_id]:
            raise self._attachment_error(
                "artifact.integrity_failed",
                "Attachment file differs from the session manifest.",
            )
        return b"".join([chunk async for chunk in content])

    def _persist_session_mutation(
        self,
        session_id: str,
        mutation: SessionStateDeltaMutation,
        start_entries: list[dict[str, Any]],
        previous: dict[str, Any] | None,
        durable: dict[str, Any] | None,
        prepared: list[dict[str, Any]],
    ) -> dict[str, Any]:
        state = self._state_from_mutation(durable, mutation)
        prepared.append(state)
        self._write_session_state(session_id, state, start_entries, previous)
        return state

    @staticmethod
    def _state_from_mutation(
        previous: dict[str, Any] | None, mutation: SessionStateDeltaMutation
    ) -> dict[str, Any]:
        if previous is None:
            state = SessionAggregateSnapshotV2(sessions=()).model_dump(mode="json")
        else:
            # Rows in the durable baseline are private and treated as immutable.
            # Copy each map/list that the delta mutates, leaving the baseline
            # available if the write fails or needs reconciliation.
            state = previous.copy()
        _FilesystemSessionState._apply_state_delta(
            state, mutation.model_dump(mode="json", exclude={"kind"}),
            copy_on_write=previous is not None,
        )
        return SessionAggregateSnapshotV2.model_validate(state).model_dump(mode="json")

    def _recover_and_matches_state(
        self, session_id: str, expected: dict[str, Any]
    ) -> bool:
        """Return whether recovery proves the requested aggregate is durable."""

        try:
            self._recover_transactions()
            snapshot = self._session_dir(session_id) / "state.json"
            if not snapshot.is_file():
                return False
            actual, _journal_count = self._read_session_aggregate(snapshot)
        except BaseException:
            return False
        return actual == expected

    def _restore_durable_state_locked(self) -> None:
        """Replace tentative in-memory aggregates with confirmed disk state."""

        combined = self._dump_state_locked()
        for key in (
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
        ):
            combined[key] = []
        for key in ("run_events", "fork_base_events", "steer_inbox"):
            combined[key] = {}
        for state in self._persisted_states.values():
            self._merge_state(combined, state)

        subscribers = self._subscribers
        derived = self._derived_state
        self._load_state_locked(combined)
        self._subscribers.update(subscribers)
        self._derived_state.update(derived)
        self._loaded_session_ids.intersection_update(self._sessions)

    async def _delete_storage_locked(
        self, session_id: str, deleted_session_ids: frozenset[str]
    ) -> None:
        locks = [
            self._storage_locks.setdefault(value, asyncio.Lock())
            for value in sorted(deleted_session_ids)
        ]
        try:
            for lock in locks:
                await lock.acquire()
            await asyncio.to_thread(
                self._delete_session_files,
                session_id,
                deleted_session_ids,
            )
        finally:
            for lock in reversed(locks):
                if lock.locked():
                    lock.release()
        for value in deleted_session_ids:
            self._storage_locks.pop(value, None)
            self._persisted_states.pop(value, None)
            self._storage_recovery_required.discard(value)
            self._legacy_rewrite_required.discard(value)
            self._journal_commits.pop(value, None)
            self._session_cache.forget(value)

    async def get_derived_state(
        self, session_id: str, namespace: str, key: str
    ) -> Any | None:
        await self._ensure_session_loaded(session_id)
        await self.get_session(session_id)
        path = self._derived_path(session_id, namespace, key)
        if not path.exists():
            return None
        try:
            payload = json.loads(await asyncio.to_thread(path.read_text, "utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise self._corrupt(
                "session_store.derived_state_corrupt",
                f"derived state {namespace!r}/{key!r} cannot be read: {exc}",
            ) from exc
        if payload.get("namespace") != namespace or payload.get("key") != key:
            raise self._corrupt(
                "session_store.derived_state_mismatch",
                "derived-state identity does not match its path",
            )
        return payload.get("value")

    async def put_derived_state(
        self, session_id: str, namespace: str, key: str, value: Any
    ) -> None:
        await self._ensure_session_loaded(session_id)
        await super().put_derived_state(session_id, namespace, key, value)
        payload = {"namespace": namespace, "key": key, "value": value}
        await asyncio.to_thread(
            self._atomic_json_write,
            self._derived_path(session_id, namespace, key),
            payload,
        )

    async def delete_derived_state(
        self, session_id: str, namespace: str, key: str
    ) -> None:
        await self._ensure_session_loaded(session_id)
        await super().delete_derived_state(session_id, namespace, key)
        path = self._derived_path(session_id, namespace, key)
        await asyncio.to_thread(path.unlink, missing_ok=True)

    async def forget_session(self, session_id: str) -> None:
        await super().forget_session(session_id)
        path = self._session_dir(session_id) / "derived"
        await asyncio.to_thread(shutil.rmtree, path, ignore_errors=True)

    def _cache_can_evict(self, session_id):
        durable = self._persisted_states.get(session_id)
        lock = self._storage_locks.get(session_id)
        if (
            durable is None or session_id in self._storage_recovery_required
            or (lock is not None and lock.locked())
        ):
            return False
        suspended = [run for run in durable["runs"] if run["state"] == RunState.SUSPENDED]
        return not suspended or (
            self._session_cache.allow_suspended
            and all(self._can_reload_manual_pause(run) for run in suspended)
        )

    def _can_reload_manual_pause(self, run):
        current = self._runs.get(run["run_id"])
        if current is None or current.revision != run["revision"]:
            return False
        suspension = self._suspensions.get(current.suspension_id)
        checkpoint = self._checkpoints.get(current.checkpoint_id)
        return (
            suspension is not None and checkpoint is not None
            and suspension.reason == SuspensionReason.MANUAL_PAUSE
            and suspension.status == SuspensionStatus.PENDING
            and suspension.resume_policy == "explicit_resume"
            and suspension.interaction_id is None
            and suspension.run_id == current.run_id
            and checkpoint.run_id == current.run_id
            and checkpoint.session_id == current.session_id
            and suspension.checkpoint_id == checkpoint.checkpoint_id
            and suspension.checkpoint_sequence == checkpoint.run_sequence
            and checkpoint.resolved_spec_hash == current.resolved_spec_hash
            and not any(
                interaction.run_id == current.run_id and interaction.status == InteractionStatus.PENDING
                for interaction in self._interactions.values()
            )
        )

    def _charge_cache(self, session_id):
        fingerprint = self._storage_fingerprint(self._session_dir(session_id))
        if fingerprint is None:
            size = self._session_cache.max_bytes
        else:
            # Canonical bytes provide a low-cost estimate for the two retained
            # representations. Journal bytes also charge uncompacted updates.
            size = 8 * sum(entry[1] for entry in fingerprint if entry is not None)
        self._session_cache.touch(session_id, size=size)

    def _evict_session_locked(self, session_id):
        run_ids = self._session_run_ids_locked(session_id)
        self._drop_session_objects_locked(session_id)
        self._loaded_session_ids.discard(session_id)
        self._persisted_states.pop(session_id, None)
        self._journal_commits.pop(session_id, None)
        self._legacy_rewrite_required.discard(session_id)
        self._storage_locks.pop(session_id, None)
        self._session_cache.forget(session_id)
        self._session_cache.evicted_suspended.discard(session_id)
        for run_id in run_ids:
            self._subscribers.pop(run_id, None)
        for key in tuple(self._derived_state):
            if key[0] == session_id:
                self._derived_state.pop(key)

    async def close(self) -> None:
        """Release the process writer lock. Calling close twice is safe."""

        if self._closed:
            return
        self._closed = True
        try:
            await self._session_cache.close()
            await asyncio.to_thread(self._flush_session_index)
        finally:
            await asyncio.to_thread(self._release_writer_lock)

    @cached_session_operation
    async def create_run(self, command, context):
        """Load only the explicitly addressed parent/Session before mutation."""

        origin = command.parent_run_id or command.background_of_run_id
        if origin is not None:
            await self._ensure_resource_loaded("runs", "run_id", origin)
        if command.session_id is not None:
            await self._ensure_session_loaded(command.session_id, missing_ok=True)
        else:
            lookup = self._read_start_lookup(command, context)
            if lookup is not None:
                await self._ensure_session_loaded(lookup["session_id"])
        return await super().create_run(command, context)

    @cached_session_operation
    async def export_session_state(self, session_id):
        await self._ensure_session_loaded(session_id)
        return await super().export_session_state(session_id)

    @cached_session_operation
    async def get_session(self, session_id):
        await self._ensure_session_loaded(session_id)
        return await super().get_session(session_id)

    async def authorize_session_actor(self, session_id, context):
        def authorize():
            with history.open_history(self, session_id, context):
                pass
        await asyncio.to_thread(authorize)

    @cached_session_operation
    async def delete_session(self, session_id, *, context=None, expected_sessions=None):
        await self._ensure_session_loaded(session_id)
        await self._ensure_descendants_loaded(session_id)
        if context is None and expected_sessions is None:
            result = await super().delete_session(session_id)
        else:
            result = await super().delete_session(session_id, context=context, expected_sessions=expected_sessions)
        self._loaded_session_ids.intersection_update(self._sessions)
        return result

    @cached_session_operation
    async def latest_authorized_session_command(self, session_id, context):
        await self._ensure_session_loaded(session_id)
        return await super().latest_authorized_session_command(session_id, context)

    async def list_session_runs(self, session_id):
        from sagents.v2.contracts.run_state import RunSnapshot

        def read():
            with history.open_history(self, session_id) as (_, _, runs):
                values = (RunSnapshot.model_validate(row) for row in json.loads(runs))
                return tuple(sorted(values, key=lambda run: (run.created_at, run.run_id)))

        return await asyncio.to_thread(read)

    async def read_session_views(self, session_ids, **options):
        from functools import partial
        from sagents.v2.runtime.session.read_views import (
            validate_view_ids,
            project_view_state,
            apply_view_delta,
            views_from_payload,
        )
        from sagents.v2.runtime.session.plugins.filesystem.metadata import read_filesystem_metadata
        ids = validate_view_ids(session_ids, options.get('run_ids'))
        result = await super().read_session_views(ids, **options)
        replay_options = {key: options[key] for key in ('include_events','run_ids') if key in options}
        def read():
            for sid in ids:
                if sid in result:
                    continue
                path = self._session_dir(sid) / 'state.json'
                if path.is_file():
                    payload = read_filesystem_metadata(self,path,
                        project=partial(project_view_state,**replay_options), apply=partial(apply_view_delta,**replay_options))
                    result.update(views_from_payload(payload,**options))
            return result
        return await asyncio.to_thread(read)

    async def report_business_events(self, *, start, end, agent_id="", max_runs=10000, max_events=100000):
        from heapq import nlargest
        from sagents.v2.runtime.session.reporting import replay_session_views, run_id_range

        lower, upper = run_id_range(start, end)

        def candidates():
            with self._index_lock:
                runs = nlargest(
                    max_runs + 1,
                    ((sid, rid) for sid, summary in self._session_index.items()
                     for rid in summary["run_ids"] if lower <= rid < upper),
                    key=lambda item: item[1],
                )
                uncertain = bool(self._unreadable_snapshots or self._index_uncertain)
            return runs, uncertain

        runs, uncertain = await asyncio.to_thread(candidates)
        report = await replay_session_views(
            self, runs, start=start, end=end, agent_id=agent_id, max_runs=max_runs, max_events=max_events,
        )
        report.cohort_truncated |= uncertain
        return report

    async def _run_metadata_batch(self, session_ids):
        rows, owners = await super()._run_metadata_batch(session_ids)

        def read():
            result, heads = list(rows), dict(owners)
            for sid in session_ids:
                if sid in heads:
                    continue
                try:
                    with history.open_history(self, sid) as (db, _, _):
                        current, owner = history.run_metadata(db)
                except SageV2Error as exc:
                    if exc.info.code != "session.not_found":
                        raise
                else:
                    result.extend(current)
                    heads.update(owner)
            return tuple(result), heads

        return await asyncio.to_thread(read)

    async def has_nonterminal_session_trees(self, session_ids):
        roots = set(session_ids)
        async with self._lock:
            live_parents = {sid: row.parent_session_id for sid, row in self._sessions.items()}
        with self._index_lock:
            summaries = dict(self._session_index)
            uncertain = set(self._index_uncertain)
            unreadable = tuple(self._unreadable_snapshots)
            paths = dict(self._index_paths)
        parents = {sid: row.get("parent_session_id") for sid, row in summaries.items()}
        parents.update(live_parents)
        selected = roots | self._descendant_ids(roots, parents.items())
        async with self._lock:
            if any(row.session_id in selected and row.state not in TERMINAL_RUN_STATES for row in self._runs.values()):
                return True
            loaded = frozenset(self._loaded_session_ids)
        if any(sid not in loaded and summaries.get(sid, {}).get("nonterminal_runs") for sid in selected):
            return True
        # Legacy/uncertain summaries are checked only within the target physical
        # tree. Parse those snapshots without installing event history in RAM.
        root_paths = tuple(self._session_dir(sid) for sid in roots)
        snapshots = {paths.get(sid, self._session_dir(sid)) / "state.json" for sid in uncertain - loaded
                     if sid in selected or any(paths.get(sid, self._session_dir(sid)).is_relative_to(root) for root in root_paths)}
        snapshots.update(path for path in unreadable if any(path.is_relative_to(root) for root in root_paths))
        def inspect():
            for snapshot in snapshots:
                if snapshot.is_file():
                    payload, _ = self._read_session_aggregate(snapshot)
                    if any(row.get("state") not in _TERMINAL_RUN_STATE_VALUES for row in payload.get("runs", ())):
                        return True
            return False
        return await asyncio.to_thread(inspect)

    async def has_nonterminal_runs(self) -> bool:
        # The host must stop admission before using this reclamation probe.
        # Read unloaded Sessions too; a suspended Run is not dispatchable.
        if await super().has_nonterminal_runs():
            return True
        loaded = frozenset(self._loaded_session_ids)
        return await asyncio.to_thread(self._has_persisted_nonterminal_runs, loaded)

    def _has_persisted_nonterminal_runs(self, loaded: frozenset[str]) -> bool:
        with self._index_lock:
            if any(
                summary["nonterminal_runs"]
                for session_id, summary in self._session_index.items()
                if session_id not in loaded
            ):
                return True
            uncertain = sorted(self._index_uncertain - loaded)
            unreadable = list(self._unreadable_snapshots)
        # Fail closed on corrupt data; the lenient peek helper is unsafe here.
        snapshots = [self._session_dir(value) / "state.json" for value in uncertain]
        for snapshot in [*snapshots, *unreadable]:
            if not snapshot.is_file():
                continue
            state, _ = self._read_session_aggregate(snapshot)
            if any(
                run.get("state") not in _TERMINAL_RUN_STATE_VALUES
                for run in state.get("runs", ())
            ):
                return True
        return False

    @cached_session_operation
    async def list_dispatchable_runs(self):
        """Load only Sessions whose summary advertises a root execution intent."""

        with self._index_lock:
            session_ids = sorted(
                {
                    session_id
                    for session_id, summary in self._session_index.items()
                    if any(run["dispatchable"] for run in summary["nonterminal_runs"])
                }
                | self._index_uncertain
            )
        for session_id in session_ids:
            await self._ensure_session_loaded(session_id, missing_ok=True)
        return await super().list_dispatchable_runs()

    @cached_session_operation
    async def list_background_delivery_sessions(self):
        with self._index_lock:
            session_ids = tuple(
                sid for sid, summary in self._session_index.items()
                if summary.get("background_task") and sid not in self._settled_background_deliveries
            )
        return tuple(sorted(set(session_ids) | set(await super().list_background_delivery_sessions())))

    @cached_session_operation
    async def commit_model_stream_batch(self, *, run, drafts, context, idempotency_key):
        await self._ensure_resource_loaded("runs", "run_id", run.run_id)
        if self._durable_stream_deltas:
            return await super().commit_model_stream_batch(
                run=run,
                drafts=drafts,
                context=context,
                idempotency_key=idempotency_key,
            )
        return await self._commit_model_stream_with_previews(
            run=run,
            drafts=drafts,
            context=context,
            idempotency_key=idempotency_key,
        )

    @cached_session_operation
    async def publish_stream_preview(self, *, run_id, **kwargs):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().publish_stream_preview(run_id=run_id, **kwargs)

    @cached_session_operation
    async def list_descendant_sessions(self, session_id):
        await self._ensure_session_loaded(session_id)
        # Polling clients need heads, not the execution ledgers. Reinstalling
        # terminal children here can evict them again on every cache prune.
        async with self._lock:
            live = {sid: row.parent_session_id for sid, row in self._sessions.items()}
            with self._index_lock:
                parents = {
                    sid: entry.get("parent_session_id")
                    for sid, entry in self._session_index.items()
                }
                # An unrelated damaged tree must not force every poll back
                # through the full journal loader.
                root = self._index_paths.get(session_id)
                uncertain = root is None or any(
                    path.is_relative_to(root) for path in self._unreadable_snapshots
                ) or any(
                    sid not in self._index_paths or self._index_paths[sid].is_relative_to(root)
                    for sid in self._index_uncertain
                )
            parents.update(live)
            ids = self._descendant_ids((session_id,), parents.items())
            heads = [self._session_snapshot(self._sessions[sid]) for sid in ids if sid in live]
            cold = ids.difference(live)

        if cold and not uncertain:
            def read_heads():
                result = []
                for sid in cold:
                    with history.open_history(self, sid) as (_, head, _runs):
                        result.append(head)
                return result

            heads.extend(await asyncio.to_thread(read_heads))
        if uncertain or any(head.parent_session_id != parents[head.session_id] for head in heads):
            # Preserve canonical validation when the index cannot be trusted.
            await self._ensure_descendants_loaded(session_id)
            return await super().list_descendant_sessions(session_id)
        return tuple(sorted(heads, key=lambda row: (row.created_at, row.session_id)))

    def _history_page(self, session_id, context, **options):
        with history.open_history(self, session_id, context) as (db, session, _):
            return history.read_page(db, session.last_sequence, **options)

    async def read_authorized_session_page(self, session_id, context, *, after_sequence, limit):
        return await asyncio.to_thread(
            self._history_page, session_id, context, after_sequence=after_sequence, limit=limit
        )

    async def read_authorized_session_page_before(self, session_id, context, *, before_sequence, limit):
        return await asyncio.to_thread(
            self._history_page, session_id, context, before_sequence=before_sequence, limit=limit
        )

    async def read_authorized_session_events(
        self, session_id, context, *, after_sequence=0, limit=None,
    ):
        if after_sequence < 0 or (limit is not None and limit < 1):
            raise ValueError("invalid Session event range")
        page = await self.read_authorized_session_page(
            session_id, context, after_sequence=after_sequence, limit=limit
        )
        return page.events

    async def read_session_events(self, session_id, **kwargs):
        return await self.read_authorized_session_events(session_id, None, **kwargs)

    async def read_authorized_history_metadata(self, session_id, context):
        return await asyncio.to_thread(history.metadata, self, session_id, context)

    async def read_authorized_tool_activity(self, session_ids, context, **options):
        from sagents.v2.contracts.errors import SageV2Error

        def read():
            result = []
            for session_id in session_ids:
                try:
                    with history.open_history(self, session_id, context) as (db, _, _):
                        result.extend(history.tool_activity(
                            db, session_id, **{**options, "limit": options["limit"] - len(result)},
                        ))
                except SageV2Error as exc:
                    if exc.info.category != ErrorCategory.AUTHORIZATION and exc.info.code != "session.not_found":
                        raise
                if len(result) == options["limit"]:
                    break
            return tuple(result)

        return await asyncio.to_thread(read)

    @cached_session_operation
    async def list_session_commit_proposals(self, session_id):
        await self._ensure_session_loaded(session_id)
        return await super().list_session_commit_proposals(session_id)

    @cached_session_operation
    async def put_attachment(self, session_id, **kwargs):
        return await super().put_attachment(session_id, **kwargs)

    @cached_session_operation
    async def get_attachment(self, session_id, artifact_id, **kwargs):
        return await super().get_attachment(session_id, artifact_id, **kwargs)

    @cached_session_operation
    async def copy_attachment(self, source_session_id, target_session_id, artifact_id, **kwargs):
        return await super().copy_attachment(source_session_id, target_session_id, artifact_id, **kwargs)

    @cached_session_operation
    async def export_session_backup(self, session_id, **kwargs):
        return await super().export_session_backup(session_id, **kwargs)

    @cached_session_operation
    async def get_run_context(self, run_id):
        return await super().get_run_context(run_id)

    @cached_session_operation
    async def get_execution_resource(self, run_id):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().get_execution_resource(run_id)

    @cached_session_operation
    async def commit_execution_resource(self, *, record, **kwargs):
        await self._ensure_resource_loaded("runs", "run_id", record.run_id)
        return await super().commit_execution_resource(record=record, **kwargs)

    @cached_session_operation
    async def get_run(self, run_id):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().get_run(run_id)

    @cached_session_operation
    async def get_run_result(self, run_id):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().get_run_result(run_id)

    @cached_session_operation
    async def find_start_run(self, session_id, idempotency_key, context):
        await self._ensure_session_loaded(session_id, missing_ok=True)
        return await super().find_start_run(session_id, idempotency_key, context)

    @cached_session_operation
    async def get_start_command(self, run_id):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().get_start_command(run_id)

    @cached_session_operation
    async def get_latest_checkpoint(self, run_id):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().get_latest_checkpoint(run_id)

    @cached_session_operation
    async def read_events(self, run_id, **kwargs):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().read_events(run_id, **kwargs)

    @cached_session_operation
    async def read_stream_previews(self, run_id, **kwargs):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().read_stream_previews(run_id, **kwargs)

    @cached_session_operation
    async def read_fork_base_events(self, run_id):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().read_fork_base_events(run_id)

    @cached_session_operation
    async def commit_run(self, *, run_id, **kwargs):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().commit_run(run_id=run_id, **kwargs)

    @cached_session_operation
    async def propose_session_commit(self, command, context):
        await self._ensure_resource_loaded("runs", "run_id", command.run_id)
        return await super().propose_session_commit(command, context)

    @cached_session_operation
    async def publish_session_commit(self, command, context):
        await self._ensure_resource_loaded(
            "session_commit_proposals", "proposal_id", command.proposal_id
        )
        return await super().publish_session_commit(command, context)

    @cached_session_operation
    async def reject_session_commit(self, command, context):
        await self._ensure_resource_loaded(
            "session_commit_proposals", "proposal_id", command.proposal_id
        )
        return await super().reject_session_commit(command, context)

    @cached_session_operation
    async def get_session_commit_proposal(self, proposal_id):
        await self._ensure_resource_loaded(
            "session_commit_proposals", "proposal_id", proposal_id
        )
        return await super().get_session_commit_proposal(proposal_id)

    @cached_session_operation
    async def get_checkpoint(self, checkpoint_id):
        await self._ensure_resource_loaded(
            "checkpoints", "checkpoint_id", checkpoint_id
        )
        return await super().get_checkpoint(checkpoint_id)

    @cached_session_operation
    async def get_suspension(self, suspension_id):
        await self._ensure_resource_loaded(
            "suspensions", "suspension_id", suspension_id
        )
        return await super().get_suspension(suspension_id)

    @cached_session_operation
    async def get_interaction(self, interaction_id):
        await self._ensure_resource_loaded(
            "interactions", "interaction_id", interaction_id
        )
        return await super().get_interaction(interaction_id)

    @cached_session_operation
    async def get_interaction_resolution(self, interaction_id):
        await self._ensure_resource_loaded(
            "interactions", "interaction_id", interaction_id
        )
        return await super().get_interaction_resolution(interaction_id)

    @cached_session_operation
    async def enqueue_steer(self, command, context):
        await self._ensure_resource_loaded("runs", "run_id", command.run_id)
        return await super().enqueue_steer(command, context)

    @cached_session_operation
    async def claim_steers(self, *, run_id, **kwargs):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().claim_steers(run_id=run_id, **kwargs)

    @cached_session_operation
    async def list_steers(self, run_id):
        await self._ensure_resource_loaded("runs", "run_id", run_id)
        return await super().list_steers(run_id)

    @cached_session_operation
    async def resolve_interaction(self, command, context):
        await self._ensure_resource_loaded("runs", "run_id", command.run_id)
        return await super().resolve_interaction(command, context)

    @cached_session_operation
    async def request_resume(self, command, context):
        await self._ensure_resource_loaded("runs", "run_id", command.run_id)
        return await super().request_resume(command, context)

    @asynccontextmanager
    async def retain_session_tree(self):
        pinned = set()

        def pin(session_id):
            if session_id not in pinned:
                self._session_cache.retain(session_id)
                pinned.add(session_id)

        try:
            yield pin
        finally:
            for session_id in pinned:
                self._session_cache.release(session_id)
            await self._session_cache.prune()

    async def subscribe_events(self, cursor):
        async with self._session_cache.operation():
            await self._ensure_resource_loaded("runs", "run_id", cursor.run_id)
            session_id = self._runs[cursor.run_id].session_id
            self._session_cache.retain(session_id)
        try:
            async with aclosing(super().subscribe_events(cursor)) as events:
                async for event in events:
                    yield event
        finally:
            self._session_cache.release(session_id)
            await self._session_cache.prune()

    def _prepare_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for path in (
            self.sessions_root,
            self.control_root,
            self.idempotency_root,
            self.locations_root,
            self.transactions_root,
            self.trash_root,
        ):
            path.mkdir(parents=True, exist_ok=True)
        metadata_path = self.control_root / "store.json"
        if metadata_path.exists():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise self._corrupt(
                    "session_store.metadata_corrupt",
                    f"store metadata cannot be read: {exc}",
                ) from exc
            stored_format = metadata.get("format")
            if stored_format not in {
                FILESYSTEM_SESSION_STORE_FORMAT_V2,
                FILESYSTEM_SESSION_STORE_FORMAT_V3,
                self.format_version,
            }:
                raise self._error(
                    "session_store.unsupported_format",
                    ErrorCategory.UNSUPPORTED_SCHEMA,
                    f"unsupported SessionStore format {stored_format!r}",
                )
            self._opened_format = str(stored_format)
            self._store_metadata = metadata
            return
        self._store_metadata = {
            "format": self.format_version,
            "store_id": new_id("store"),
        }
        self._atomic_json_write(metadata_path, self._store_metadata)

    def _upgrade_store_metadata(self) -> None:
        """Advertise the current writer while retaining legacy snapshot readers."""

        if self._opened_format == self.format_version:
            return
        self._store_metadata = {
            **self._store_metadata,
            "format": self.format_version,
            "read_compatible_from": FILESYSTEM_SESSION_STORE_FORMAT_V2,
        }
        self._atomic_json_write(
            self.control_root / "store.json",
            self._store_metadata,
        )

    def _normalize_existing_session_locations(self) -> None:
        """Re-home early-v2 sibling children into the nested Session tree.

        The operation only examines snapshots already using the current v2
        schema. It never reads or imports Desktop v1 storage. Location files
        are disposable plugin metadata and are rebuilt from the physical tree.
        """

        records: dict[str, tuple[str | None, Path]] = {}
        for session_id, summary in self._session_index.items():
            parent_id = summary.get("parent_session_id")
            records[session_id] = (
                str(parent_id) if parent_id is not None else None,
                self._index_paths[session_id],
            )

        expected_locations = {
            f"{self._safe_segment(session_id)}.json" for session_id in records
        }
        for location in self.locations_root.glob("*.json"):
            if location.name not in expected_locations:
                location.unlink(missing_ok=True)

        desired: dict[str, Path] = {}
        resolving: set[str] = set()

        def desired_path(session_id: str) -> Path:
            cached = desired.get(session_id)
            if cached is not None:
                return cached
            if session_id in resolving:
                raise self._corrupt(
                    "session_store.parent_cycle",
                    f"Session lineage contains a cycle at {session_id!r}",
                )
            resolving.add(session_id)
            parent_id, _current = records[session_id]
            if parent_id in records:
                target = (
                    desired_path(parent_id)
                    / "sub_sessions"
                    / self._safe_segment(session_id)
                )
            else:
                target = self.sessions_root / self._safe_segment(session_id)
            resolving.remove(session_id)
            desired[session_id] = target.resolve()
            return desired[session_id]

        for session_id in records:
            desired_path(session_id)

        current = {session_id: path for session_id, (_, path) in records.items()}
        for session_id in sorted(desired, key=lambda key: len(desired[key].parts)):
            source = current[session_id]
            target = desired[session_id]
            if source != target:
                if target.exists():
                    raise self._corrupt(
                        "session_store.path_conflict",
                        f"cannot move Session {session_id!r} into occupied path {target}",
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                source.replace(target)
                self._fsync_directory(source.parent)
                self._fsync_directory(target.parent)
                # Nested descendants travel with their moved ancestor.
                for other, path in current.items():
                    if path == source or path.is_relative_to(source):
                        current[other] = target / path.relative_to(source)
            self._write_location(session_id, target)
            self._index_paths[session_id] = target

    def _scan_session_index(self) -> None:
        """Summarize every persisted Session, reading full state only on a miss.

        A cached summary is trusted only while the snapshot and journal file
        identities still match the ones recorded with it, so external edits,
        crashes, and older writers all fall back to an authoritative read.
        """

        index: dict[str, dict[str, Any]] = {}
        paths: dict[str, Path] = {}
        unreadable: list[Path] = []
        for snapshot in sorted(self.sessions_root.rglob("state.json")):
            session_dir = snapshot.parent
            if (
                session_dir.parent != self.sessions_root
                and session_dir.parent.name != "sub_sessions"
            ):
                continue
            summary = self._read_cached_summary(session_dir)
            if summary is None:
                try:
                    state, _journal_count = self._read_session_aggregate(snapshot)
                except Exception:
                    # Full validation reports the typed corruption error when
                    # this Session is requested; it must not block healthy ones.
                    unreadable.append(snapshot)
                    continue
                summary = self._session_summary(state)
                if summary is None:
                    unreadable.append(snapshot)
                    continue
                self._write_summary_file(session_dir, summary)
            session_id = summary["session_id"]
            if session_id in index:
                raise self._corrupt(
                    "session_store.duplicate_session",
                    f"Session {session_id!r} has more than one snapshot",
                )
            index[session_id] = summary
            paths[session_id] = session_dir

        expected = {f"{self._safe_segment(session_id)}.json" for session_id in index}
        for path in self.index_root.glob("*.json"):
            if path.name not in expected:
                path.unlink(missing_ok=True)
        with self._index_lock:
            self._session_index = index
            self._index_paths = paths
            self._unreadable_snapshots = unreadable

    @staticmethod
    def _session_summary(state: dict[str, Any]) -> dict[str, Any] | None:
        rows = state.get("sessions", ())
        if len(rows) != 1 or not rows[0].get("session_id"):
            return None
        runs = state.get("runs", ())
        nonterminal = []
        for run in runs:
            run_state = run.get("state")
            if run_state in _TERMINAL_RUN_STATE_VALUES:
                continue
            command = run.get("start_command")
            nonterminal.append(
                {
                    "run_id": str(run["run_id"]),
                    "state": run_state,
                    "dispatchable": run_state in _DISPATCHABLE_RUN_STATE_VALUES
                    and run.get("request_context") is not None
                    and command is not None
                    and command.get("parent_run_id") is None,
                }
            )
        parent_id = rows[0].get("parent_session_id")
        return {
            "session_id": str(rows[0]["session_id"]),
            "parent_session_id": str(parent_id) if parent_id is not None else None,
            "run_ids": [str(run["run_id"]) for run in runs],
            "background_task": any(
                (run.get("start_command") or {}).get("background_of_run_id") for run in runs
            ),
            "nonterminal_runs": nonterminal,
        }

    @staticmethod
    def _storage_fingerprint(session_dir: Path) -> list[Any] | None:
        values: list[Any] = []
        for name in ("state.json", "journal.jsonl"):
            try:
                stat = (session_dir / name).stat()
            except FileNotFoundError:
                values.append(None)
                continue
            except OSError:
                return None
            values.append([stat.st_ino, stat.st_size, stat.st_mtime_ns])
        return values

    def _summary_path(self, session_id: str) -> Path:
        return self.index_root / f"{self._safe_segment(session_id)}.json"

    def _read_cached_summary(self, session_dir: Path) -> dict[str, Any] | None:
        try:
            payload = json.loads(
                (self.index_root / f"{session_dir.name}.json").read_bytes()
            )
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get("format") != SESSION_INDEX_FORMAT:
            return None
        fingerprint = self._storage_fingerprint(session_dir)
        if fingerprint is None or payload.get("fingerprint") != fingerprint:
            return None
        summary = payload.get("summary")
        if (
            not isinstance(summary, dict)
            or not isinstance(summary.get("session_id"), str)
            or self._safe_segment(summary["session_id"]) != session_dir.name
            or not isinstance(summary.get("run_ids"), list)
            or not isinstance(summary.get("nonterminal_runs"), list)
        ):
            return None
        return summary

    def _write_summary_file(self, session_dir: Path, summary: dict[str, Any]) -> bool:
        """Persist one summary stamped with the files it was derived from."""

        fingerprint = self._storage_fingerprint(session_dir)
        if fingerprint is None:
            return False
        try:
            self._atomic_json_write(
                self._summary_path(summary["session_id"]),
                {
                    "format": SESSION_INDEX_FORMAT,
                    "fingerprint": fingerprint,
                    "summary": summary,
                },
            )
        except OSError as exc:
            LOGGER.warning(
                "session.filesystem.index_write_failed",
                "failed to persist Session index summary",
                session_id=summary["session_id"],
                error=str(exc),
            )
            return False
        return True

    def _record_session_summary(
        self, session_id: str, session_dir: Path, state: dict[str, Any]
    ) -> None:
        """Refresh the summary in the same critical section as the durable write."""

        summary = self._session_summary(state)
        if summary is None:
            return
        with self._index_lock:
            previous = self._session_index.get(session_id)
            self._session_index[session_id] = summary
            self._index_paths[session_id] = session_dir
            self._index_uncertain.discard(session_id)
            self._index_dirty.add(session_id)
        # Run boundaries are rare; persisting them immediately keeps the cache
        # valid when the host is killed after a Run finishes.
        if previous != summary and self._write_summary_file(session_dir, summary):
            with self._index_lock:
                self._index_dirty.discard(session_id)

    def _mark_summary_uncertain(self, session_id: str) -> None:
        # A persisted summary self-invalidates once the files it was stamped
        # with change, so only the in-memory view needs to be distrusted.
        with self._index_lock:
            self._index_uncertain.add(session_id)
            self._index_dirty.discard(session_id)

    def _forget_session_summaries(self, session_ids) -> None:
        with self._index_lock:
            for session_id in session_ids:
                self._session_index.pop(session_id, None)
                self._index_paths.pop(session_id, None)
                self._index_dirty.discard(session_id)
                self._index_uncertain.discard(session_id)
        for session_id in session_ids:
            self._summary_path(session_id).unlink(missing_ok=True)

    def _flush_session_index(self) -> None:
        with self._filesystem_lock:
            with self._index_lock:
                pending = [
                    (session_id, self._session_index.get(session_id))
                    for session_id in sorted(self._index_dirty)
                ]
                self._index_dirty.clear()
            for session_id, summary in pending:
                if summary is None:
                    continue
                try:
                    session_dir = self._session_dir(session_id)
                except SessionStoreCorruptionError:
                    continue
                self._write_summary_file(session_dir, summary)

    def _acquire_writer_lock(self) -> None:
        if fcntl is None and msvcrt is None:
            self._writer_handle.close()
            raise self._error(
                "session_store.lock_unsupported",
                ErrorCategory.UNSUPPORTED_SCHEMA,
                "the filesystem SessionStore requires an advisory-lock adapter",
            )
        try:
            if fcntl is not None:
                fcntl.flock(self._writer_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                # Always lock the same byte, including in a newly created file.
                self._writer_handle.seek(0)
                assert msvcrt is not None
                msvcrt.locking(self._writer_handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self._writer_handle.close()
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            raise StoreInUseError(
                RuntimeErrorInfo(
                    code="session_store.in_use",
                    category=ErrorCategory.CONFLICT,
                    message=f"SessionStore root is already owned: {self.root}",
                    safe_to_resume=True,
                )
            ) from exc

    def _release_writer_lock(self) -> None:
        handle = getattr(self, "_writer_handle", None)
        if handle is None or handle.closed:
            return
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        handle.close()

    def _write_snapshot(self, path: Path, state: dict[str, Any]) -> None:
        current_revision = int(state["sessions"][0]["revision"])
        # The mutation path has already validated and normalized state. Use
        # that same JSON representation for both the checksum and the file.
        normalized = {
            "format": self.format_version,
            "write_id": new_id("session_write"),
            "current_session_revision": current_revision,
            "state": state,
        }
        encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256()
        for part in encoder.iterencode(normalized):
            digest.update(part.encode("utf-8"))
        payload = {**normalized, "checksum": f"sha256:{digest.hexdigest()}"}
        self._atomic_chunks_write(
            path, (part.encode("utf-8") for part in encoder.iterencode(payload)),
        )
        if state["sessions"][0].get("owner") is not None:
            record_owner(path, self._atomic_json_write)

    @classmethod
    def _matches_legacy_unordered_checksum(cls, payload: dict[str, Any]) -> bool:
        """Recognize the v4 checksum bug caused only by FileOperation ordering.

        Older v4 writers hashed one Pydantic serialization and persisted a
        second. ``frozenset[FileOperation]`` could use a different order in the
        two serializations. Enumerating this six-value set lets us prove the
        stored digest matches the same payload under another legal ordering;
        arbitrary checksum mismatches remain corruption.
        """

        if payload.get("format") != cls.format_version:
            return False
        stored_checksum = payload.get("checksum")
        if not isinstance(stored_checksum, str):
            return False
        unsigned = {key: value for key, value in payload.items() if key != "checksum"}
        state = unsigned.get("state")
        if not isinstance(state, dict):
            return False

        grouped_paths: dict[tuple[str, ...], list[tuple[object, ...]]] = {}

        def register_path(path: tuple[object, ...]) -> None:
            current: Any = unsigned
            try:
                for part in path:
                    current = current[part]
            except (KeyError, IndexError, TypeError):
                return
            if (
                not isinstance(current, list)
                or not current
                or len(current) > len(_FILE_OPERATION_VALUES)
                or any(not isinstance(value, str) for value in current)
                or len(set(current)) != len(current)
                or any(value not in _FILE_OPERATION_VALUES for value in current)
            ):
                return
            grouped_paths.setdefault(tuple(sorted(current)), []).append(path)

        for index, _record in enumerate(state.get("execution_resources", ())):
            register_path(
                (
                    "state",
                    "execution_resources",
                    index,
                    "sandbox_spec",
                    "filesystem",
                    "allowed_operations",
                )
            )
        for index, _result in enumerate(
            state.get("execution_resource_command_results", ())
        ):
            register_path(
                (
                    "state",
                    "execution_resource_command_results",
                    index,
                    "record",
                    "sandbox_spec",
                    "filesystem",
                    "allowed_operations",
                )
            )
        if not grouped_paths:
            return False

        groups = tuple(grouped_paths.items())
        permutation_count = 1
        permutations: list[tuple[tuple[str, ...], ...]] = []
        for values, _paths in groups:
            candidates = tuple(itertools.permutations(values))
            permutation_count *= len(candidates)
            if permutation_count > _LEGACY_CHECKSUM_PERMUTATION_LIMIT:
                return False
            permutations.append(candidates)

        candidate = deepcopy(unsigned)

        def replace(path: tuple[object, ...], value: tuple[str, ...]) -> None:
            current: Any = candidate
            for part in path[:-1]:
                current = current[part]
            current[path[-1]] = list(value)

        for combination in itertools.product(*permutations):
            for (_values, paths), ordered in zip(groups, combination, strict=True):
                for path in paths:
                    replace(path, ordered)
            if cls._checksum(candidate) == stored_checksum:
                return True
        return False

    def _refresh_session_views(self, session_id: str, state: dict[str, Any]) -> None:
        """Best-effort human-readable projection of the SessionStore contract.

        ``state.json`` remains the only recovery input.  These files mirror the
        standard Session/Run/Event/Checkpoint interfaces and can therefore be
        regenerated after an interrupted projection write without changing
        runtime semantics.
        """

        try:
            self._materialize_session_views(session_id, state)
        except Exception as exc:
            LOGGER.exception(
                "session.filesystem.view_refresh_failed",
                "failed to refresh Session file views",
                exc,
                session_id=session_id,
            )

    def _materialize_session_views(
        self, session_id: str, state: dict[str, Any]
    ) -> None:
        session_rows = state.get("sessions", ())
        if len(session_rows) != 1 or session_rows[0].get("session_id") != session_id:
            raise ValueError("Session view state must contain exactly its owner")
        session = dict(session_rows[0])
        session_dir = self._session_dir(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        runs_dir = session_dir / "runs"
        commits_dir = session_dir / "commits"
        sub_sessions_dir = session_dir / "sub_sessions"
        for path in (
            runs_dir,
            commits_dir,
            sub_sessions_dir,
            session_dir / "derived",
        ):
            path.mkdir(parents=True, exist_ok=True)

        runs = [dict(value) for value in state.get("runs", ())]
        session_events = sorted(
            (
                event
                for events in state.get("run_events", {}).values()
                for event in events
                if event.get("session_sequence") is not None
            ),
            key=lambda event: int(event["session_sequence"]),
        )
        self._atomic_jsonl_write(session_dir / "events.jsonl", session_events)

        checkpoints = self._group_by_run(state.get("checkpoints", ()))
        suspensions = self._group_by_run(state.get("suspensions", ()))
        interactions = self._group_by_run(state.get("interactions", ()))
        resolutions = {
            value["interaction_id"]: value
            for value in state.get("interaction_resolutions", ())
        }
        for run in runs:
            run_id = str(run["run_id"])
            run_dir = runs_dir / self._safe_segment(run_id)
            run_dir.mkdir(parents=True, exist_ok=True)
            command = run.pop("start_command", None)
            self._atomic_json_write(
                run_dir / "run.json",
                {"format": SESSION_LAYOUT_FORMAT, "run": run},
            )
            self._write_optional_json(
                run_dir / "command.json",
                {"format": SESSION_LAYOUT_FORMAT, "command": command}
                if command is not None
                else None,
            )
            self._atomic_jsonl_write(
                run_dir / "events.jsonl",
                state.get("run_events", {}).get(run_id, ()),
            )
            self._write_optional_jsonl(
                run_dir / "fork-base-events.jsonl",
                state.get("fork_base_events", {}).get(run_id, ()),
            )
            self._write_entity_directory(
                run_dir / "checkpoints",
                checkpoints.get(run_id, ()),
                "checkpoint_id",
            )
            self._write_entity_directory(
                run_dir / "suspensions",
                suspensions.get(run_id, ()),
                "suspension_id",
            )
            interaction_dir = run_dir / "interactions"
            interaction_dir.mkdir(parents=True, exist_ok=True)
            for interaction in interactions.get(run_id, ()):
                interaction_id = str(interaction["interaction_id"])
                self._atomic_json_write(
                    interaction_dir / f"{self._safe_segment(interaction_id)}.json",
                    {
                        "format": SESSION_LAYOUT_FORMAT,
                        "request": interaction,
                        "resolution": resolutions.get(interaction_id),
                    },
                )
            self._write_optional_json(
                run_dir / "steers.json",
                {
                    "format": SESSION_LAYOUT_FORMAT,
                    "entries": state.get("steer_inbox", {}).get(run_id, ()),
                }
                if state.get("steer_inbox", {}).get(run_id)
                else None,
            )

        for proposal in state.get("session_commit_proposals", ()):
            proposal_id = str(proposal["proposal_id"])
            self._atomic_json_write(
                commits_dir / f"{self._safe_segment(proposal_id)}.json",
                {"format": SESSION_LAYOUT_FORMAT, "proposal": proposal},
            )
        # Written last: a manifest matching the aggregate proves every view
        # above was completed for this revision.
        self._atomic_json_write(
            session_dir / "session.json",
            self._session_manifest(session, runs),
        )

    @staticmethod
    def _session_manifest(session: dict[str, Any], runs) -> dict[str, Any]:
        return {
            "format": SESSION_LAYOUT_FORMAT,
            "authoritative_state": "state.json",
            "session": session,
            "run_ids": [value["run_id"] for value in runs],
        }

    def _session_views_current(
        self, session_dir: Path, state: dict[str, Any]
    ) -> bool:
        runs = state.get("runs", ())
        expected = self._session_manifest(dict(state["sessions"][0]), runs)
        try:
            manifest = json.loads((session_dir / "session.json").read_bytes())
        except (OSError, ValueError):
            return False
        if manifest != expected:
            return False
        return all(
            (session_dir / "runs" / self._safe_segment(str(run["run_id"])) / name).is_file()
            for run in runs
            for name in ("run.json", "events.jsonl")
        )

    @staticmethod
    def _group_by_run(values) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for value in values:
            grouped.setdefault(str(value["run_id"]), []).append(value)
        return grouped

    def _write_entity_directory(
        self,
        root: Path,
        values,
        identity_key: str,
    ) -> None:
        root.mkdir(parents=True, exist_ok=True)
        for value in values:
            identity = str(value[identity_key])
            self._atomic_json_write(
                root / f"{self._safe_segment(identity)}.json",
                {"format": SESSION_LAYOUT_FORMAT, "value": value},
            )

    def _write_optional_json(self, path: Path, payload: dict[str, Any] | None) -> None:
        if payload is None:
            path.unlink(missing_ok=True)
            return
        self._atomic_json_write(path, payload)

    def _write_optional_jsonl(self, path: Path, rows) -> None:
        rows = tuple(rows)
        if not rows:
            path.unlink(missing_ok=True)
            return
        self._atomic_jsonl_write(path, rows)

    @classmethod
    def _atomic_jsonl_write(cls, path: Path, rows) -> None:
        cls._atomic_chunks_write(path, (cls._canonical_json(dict(row)) + b"\n" for row in rows))

    def _write_session_state(
        self,
        session_id: str,
        state: dict[str, Any],
        start_entries: list[dict[str, Any]],
        previous: dict[str, Any] | None,
    ) -> None:
        with self._filesystem_lock:
            try:
                session_dir = self._write_session_files(
                    session_id, state, start_entries, previous
                )
            except BaseException:
                # The journal may or may not hold this commit; only a full
                # read can tell which Runs are still active.
                self._mark_summary_uncertain(session_id)
                raise
            self._record_session_summary(session_id, session_dir, state)

    def _write_session_files(
        self,
        session_id: str,
        state: dict[str, Any],
        start_entries: list[dict[str, Any]],
        previous: dict[str, Any] | None,
    ) -> Path:
        with self._filesystem_lock:
            session_dir = self._session_dir_for_state(session_id, state)
            snapshot = session_dir / "state.json"
            is_new = not snapshot.exists()
            transaction = None
            if is_new:
                transaction = self._write_transaction("create", session_id)
                session_dir.mkdir(parents=True, exist_ok=True)
                (session_dir / "derived").mkdir(exist_ok=True)

            journal = session_dir / "journal.jsonl"
            fingerprint = self._storage_fingerprint(session_dir)
            event_appends = None
            compacted = is_new or previous is None or self._journal_has_partial_tail(journal)
            if compacted:
                # Publish the proved complete prefix and this commit together.
                # Appending after a torn tail would turn it into a corrupt record.
                self._write_snapshot(snapshot, state)
                self._atomic_bytes_write(journal, b"")
                self._journal_commits[session_id] = 0
            else:
                delta = self._state_delta(previous, state)
                if not delta["replacements"].get("run_events") and not delta["map_deletes"].get("run_events"):
                    event_appends = delta["appends"].get("run_events", {})
                mutation = SessionStateDeltaMutation(kind="state_delta", **delta)
                previous_revision = int(previous["sessions"][0]["revision"])
                current_revision = int(state["sessions"][0]["revision"])
                unsigned = {
                    "format": "sage.filesystem-session-journal/v4",
                    "mutation_id": new_id("session_mutation"),
                    "previous_session_revision": previous_revision,
                    "current_session_revision": current_revision,
                    "mutation": mutation.model_dump(mode="json"),
                }
                normalized = SessionMutationEnvelope(
                    **unsigned,
                    checksum="pending",
                ).model_dump(mode="json", exclude={"checksum"})
                envelope = {
                    **normalized,
                    "checksum": self._checksum(normalized),
                }
                self._append_journal_line(journal, envelope)
                count = self._journal_commits.get(session_id, 0) + 1
                self._journal_commits[session_id] = count
                if (
                    count >= JOURNAL_COMPACT_COMMITS
                    or journal.stat().st_size >= JOURNAL_COMPACT_BYTES
                ):
                    # Snapshot replacement precedes journal trimming. Recovery
                    # skips already-included envelopes if a crash lands between.
                    self._write_snapshot(snapshot, state)
                    self._atomic_bytes_write(journal, b"")
                    self._journal_commits[session_id] = 0
                    compacted = True

            if compacted:
                self._refresh_session_views(session_id, state)

            for entry in start_entries:
                self._write_start_idempotency(entry, session_id)
            if transaction is not None:
                transaction.unlink(missing_ok=True)
                self._fsync_directory(self.transactions_root)
            try:
                history.publish(
                    session_dir, state, self._storage_fingerprint(session_dir),
                    appends=event_appends, previous_fingerprint=fingerprint,
                )
            except Exception as exc:
                LOGGER.exception(
                    "session.filesystem.history_refresh_failed",
                    "The Session history index will be rebuilt on the next read",
                    exc,
                    session_id=session_id,
                )
            return session_dir

    @staticmethod
    def _journal_has_partial_tail(path: Path) -> bool:
        try:
            with path.open("rb") as stream:
                if stream.seek(0, os.SEEK_END) == 0:
                    return False
                stream.seek(-1, os.SEEK_END)
                return stream.read(1) != b"\n"
        except FileNotFoundError:
            return False

    @classmethod
    def _append_journal_line(cls, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        encoded = cls._canonical_json(payload) + b"\n"
        with path.open("ab") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())

    @classmethod
    def _state_delta(
        cls, previous: dict[str, Any], current: dict[str, Any]
    ) -> dict[str, Any]:
        identities = {
            "sessions": ("session_id",),
            "runs": ("run_id",),
            "start_idempotency": (
                "tenant_id",
                "principal_id",
                "idempotency_key",
            ),
            "command_results": ("run_id", "idempotency_key"),
            "execution_resources": ("run_id",),
            "execution_resource_command_results": ("run_id", "idempotency_key"),
            "checkpoints": ("checkpoint_id",),
            "suspensions": ("suspension_id",),
            "interactions": ("interaction_id",),
            "interaction_resolutions": ("interaction_id",),
            "session_commit_proposals": ("proposal_id",),
            "session_commit_command_results": ("target_id", "idempotency_key"),
        }
        upserts: dict[str, list[dict[str, Any]]] = {}
        deletes: dict[str, list[list[Any]]] = {}
        for collection, keys in identities.items():
            old_rows = {
                tuple(value.get(key) for key in keys): value
                for value in previous.get(collection, ())
            }
            new_rows = {
                tuple(value.get(key) for key in keys): value
                for value in current.get(collection, ())
            }
            changed = [
                value
                for identity, value in new_rows.items()
                if old_rows.get(identity) != value
            ]
            removed = [list(identity) for identity in old_rows.keys() - new_rows.keys()]
            if changed:
                upserts[collection] = changed
            if removed:
                deletes[collection] = removed

        appends: dict[str, dict[str, list[dict[str, Any]]]] = {}
        replacements: dict[str, dict[str, list[dict[str, Any]]]] = {}
        map_deletes: dict[str, list[str]] = {}
        for collection in ("run_events",):
            old_map = previous.get(collection, {})
            new_map = current.get(collection, {})
            for key, rows in new_map.items():
                old_rows = old_map.get(key, ())
                if len(rows) < len(old_rows) or rows[: len(old_rows)] != old_rows:
                    replacements.setdefault(collection, {})[key] = rows
                elif len(rows) > len(old_rows):
                    appends.setdefault(collection, {})[key] = rows[len(old_rows) :]
            removed = sorted(set(old_map) - set(new_map))
            if removed:
                map_deletes[collection] = removed
        for collection in ("fork_base_events", "steer_inbox"):
            old_map = previous.get(collection, {})
            new_map = current.get(collection, {})
            changed = {
                key: rows for key, rows in new_map.items() if old_map.get(key) != rows
            }
            if changed:
                replacements[collection] = changed
            removed = sorted(set(old_map) - set(new_map))
            if removed:
                map_deletes[collection] = removed
        return {
            "upserts": upserts,
            "deletes": deletes,
            "appends": appends,
            "replacements": replacements,
            "map_deletes": map_deletes,
        }

    @staticmethod
    def _apply_state_delta(
        state: dict[str, Any], delta: dict[str, Any], *, copy_on_write: bool = False,
    ) -> None:
        identities = {
            "sessions": ("session_id",),
            "runs": ("run_id",),
            "start_idempotency": (
                "tenant_id",
                "principal_type",
                "principal_id",
                "idempotency_key",
            ),
            "command_results": ("run_id", "idempotency_key"),
            "execution_resources": ("run_id",),
            "execution_resource_command_results": ("run_id", "idempotency_key"),
            "checkpoints": ("checkpoint_id",),
            "suspensions": ("suspension_id",),
            "interactions": ("interaction_id",),
            "interaction_resolutions": ("interaction_id",),
            "session_commit_proposals": ("proposal_id",),
            "session_commit_command_results": ("target_id", "idempotency_key"),
        }
        for collection, rows in delta.get("patches", {}).items():
            keys = identities[collection]
            current = {tuple(row.get(key) for key in keys): row for row in state.get(collection, ())}
            for row in rows:
                identity = tuple(row.get(key) for key in keys)
                if identity not in current:
                    raise ValueError(f"cannot patch missing {collection} row: {identity}")
                current[identity] = {**current[identity], **row}
            state[collection] = list(current.values())
        for collection, rows in delta.get("upserts", {}).items():
            keys = identities[collection]
            current = {
                tuple(value.get(key) for key in keys): value
                for value in state.get(collection, ())
            }
            for value in rows:
                current[tuple(value.get(key) for key in keys)] = value
            state[collection] = list(current.values())
        for collection, rows in delta.get("deletes", {}).items():
            keys = identities[collection]
            removed = {tuple(value) for value in rows}
            state[collection] = [
                value
                for value in state.get(collection, ())
                if tuple(value.get(key) for key in keys) not in removed
            ]
        if copy_on_write:
            maps = delta.get("appends", {}).keys() | delta.get("replacements", {}).keys() | delta.get("map_deletes", {}).keys()
            for collection in maps:
                state[collection] = dict(state.get(collection, {}))
            for collection, values in delta.get("appends", {}).items():
                for key in values:
                    if key in state[collection]:
                        state[collection][key] = list(state[collection][key])
        for collection, values in delta.get("appends", {}).items():
            target = state.setdefault(collection, {})
            for key, rows in values.items():
                target.setdefault(key, []).extend(rows)
        for collection, values in delta.get("replacements", {}).items():
            state.setdefault(collection, {}).update(values)
        for collection, keys in delta.get("map_deletes", {}).items():
            for key in keys:
                state.setdefault(collection, {}).pop(key, None)

    async def _ensure_session_loaded(
        self, session_id: str, *, missing_ok: bool = False
    ) -> None:
        if session_id not in self._loaded_session_ids:
            async with self._load_lock:
                async with self._lock:
                    if not self._repair_loaded_session_marker_locked(session_id):
                        snapshot = self._session_dir(session_id) / "state.json"
                        if not snapshot.exists():
                            if missing_ok:
                                return
                            raise self._not_found("session.not_found", session_id)
                        await self._install_from_disk(snapshot, session_id)
        self._session_cache.pin(session_id)

    async def _ensure_descendants_loaded(self, session_id: str) -> None:
        root = self._session_dir(session_id)
        snapshots = sorted(
            (
                path for path in root.rglob("state.json")
                if path.parent != root and "sub_sessions" in path.relative_to(root).parts
            ),
            key=lambda path: len(path.parts),
        )
        with self._index_lock:
            indexed = {path: value for value, path in self._index_paths.items()}
        async with self._load_lock:
            async with self._lock:
                for snapshot in snapshots:
                    child = indexed.get(snapshot.parent)
                    if child is None or not self._repair_loaded_session_marker_locked(child):
                        child = await self._install_from_disk(snapshot, child)
                    self._session_cache.pin(child)

    def _repair_loaded_session_marker_locked(self, session_id: str) -> bool:
        if session_id not in self._sessions:
            return False
        self._loaded_session_ids.add(session_id)
        return True

    async def _ensure_resource_loaded(self, collection, identity_key, identity) -> None:
        def owner():
            mappings = {
                "runs": self._runs,
                "checkpoints": self._checkpoints,
                "suspensions": self._suspensions,
                "interactions": self._interactions,
                "session_commit_proposals": self._session_commit_proposals,
            }
            row = mappings[collection].get(identity)
            if row is None:
                return None
            if collection in {"suspensions", "interactions"}:
                return self._runs[row.run_id].session_id
            return row.session_id

        session_id = owner()
        if session_id is None:
            async with self._load_lock:
                session_id = owner()
                if session_id is None:
                    match = await asyncio.to_thread(
                        self._locate_resource_snapshot, collection, identity_key, identity
                    )
                    if match is None:
                        raise self._not_found(f"{identity_key}.not_found", identity)
                    async with self._lock:
                        session_id = owner()
                        if session_id is None:
                            session_id = await self._install_from_disk(match, None)
        self._session_cache.pin(session_id)

    async def _install_from_disk(self, snapshot, expected_session_id):
        session_id, durable, prepared, journal_count, snapshot_format = await asyncio.to_thread(
            self._load_one_session, snapshot, expected_session_id
        )
        # A child can be in the coordinator before its filesystem index is
        # published. Keep the live row when a concurrent tree reader finds it.
        if self._repair_loaded_session_marker_locked(session_id):
            return session_id
        try:
            install_session_objects(self, prepared)
        except AggregateCorruptionError as exc:
            raise SessionStoreCorruptionError(exc.info) from exc
        self._loaded_session_ids.add(session_id)
        self._persisted_states[session_id] = durable
        self._journal_commits[session_id] = journal_count
        if snapshot_format != self.format_version:
            self._legacy_rewrite_required.add(session_id)
        self._charge_cache(session_id)
        return session_id

    def _locate_resource_snapshot(
        self, collection: str, identity_key: str, identity: str
    ) -> Path | None:
        # This is a compatibility locator for APIs that carry only a Run or
        # checkpoint ID. It peeks at one snapshot at a time and loads only
        # the matching Session; it never constructs a Session catalog.
        if collection == "runs" and identity_key == "run_id":
            return self._locate_run_snapshot(identity)
        for snapshot in self.sessions_root.rglob("state.json"):
            state = self._peek_snapshot_state(snapshot)
            if any(
                value.get(identity_key) == identity
                for value in state.get(collection, ())
            ):
                rows = state.get("sessions", ())
                if len(rows) == 1 and rows[0].get("session_id"):
                    self._write_location(str(rows[0]["session_id"]), snapshot.parent)
                return snapshot
        return None

    def _locate_run_snapshot(self, run_id: str) -> Path | None:
        # The index covers every readable persisted Session, so a miss is
        # authoritative; unreadable snapshots were never locatable by peeking.
        with self._index_lock:
            indexed = [
                session_id
                for session_id, summary in self._session_index.items()
                if run_id in summary["run_ids"]
            ]
            uncertain = sorted(self._index_uncertain)
        for session_id in indexed:
            snapshot = self._session_dir(session_id) / "state.json"
            if snapshot.is_file():
                return snapshot
        for session_id in uncertain:
            snapshot = self._session_dir(session_id) / "state.json"
            if snapshot.is_file() and any(
                value.get("run_id") == run_id
                for value in self._peek_snapshot_state(snapshot).get("runs", ())
            ):
                return snapshot
        return None

    def _peek_snapshot_state(self, snapshot: Path) -> dict[str, Any]:
        try:
            state, _count = self._read_session_aggregate(snapshot)
            return state
        except Exception:
            # Full validation produces the typed corruption error if this is
            # the requested Session. Unrelated damaged Sessions do not prevent
            # a known healthy Session from being opened.
            return {}

    def _load_one_session(
        self, snapshot: Path, expected_session_id: str | None
    ):
        aggregate_state, journal_count, snapshot_format = (
            self._read_session_aggregate_with_format(snapshot)
        )
        session_rows = aggregate_state.get("sessions", ())
        if len(session_rows) != 1:
            raise self._corrupt(
                "session_store.aggregate_corrupt",
                f"snapshot {snapshot} does not contain exactly one Session",
            )
        session_id = session_rows[0]["session_id"]
        if expected_session_id is not None and session_id != expected_session_id:
            raise self._corrupt(
                "session_store.path_mismatch",
                f"snapshot path for {expected_session_id!r} contains {session_id!r}",
            )
        if self._session_dir(session_id) != snapshot.parent:
            raise self._corrupt(
                "session_store.path_mismatch",
                f"Session {session_id!r} is stored under the wrong directory",
            )

        prepared = SessionStoreCoordinator()
        prepared._load_state_locked(aggregate_state)
        for entry in aggregate_state.get("start_idempotency", ()):
            self._write_start_idempotency(entry, session_id)
        if not self._session_views_current(snapshot.parent, aggregate_state):
            self._refresh_session_views(session_id, aggregate_state)
        return session_id, deepcopy(aggregate_state), prepared, journal_count, snapshot_format

    def _read_start_lookup(self, command, context) -> dict[str, Any] | None:
        identity = {
            "tenant_id": context.actor.tenant_id,
            "principal_type": context.actor.principal_type.value,
            "principal_id": context.actor.principal_id,
            "idempotency_key": command.idempotency_key,
        }
        path = self._start_idempotency_path(identity)
        if not path.exists():
            # v4 lookups created before principal_type was part of the scope.
            # Loading that aggregate is safe: the coordinator derives the old
            # type from its trusted Run context before deciding idempotency.
            legacy_identity = dict(identity)
            legacy_identity.pop("principal_type")
            path = self._start_idempotency_path(legacy_identity)
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise self._corrupt(
                "session_store.idempotency_corrupt",
                f"idempotency lookup {path} cannot be read: {exc}",
            ) from exc
        if value.get("format") not in {
            FILESYSTEM_SESSION_STORE_FORMAT_V2,
            FILESYSTEM_SESSION_STORE_FORMAT_V3,
            self.format_version,
        }:
            raise self._corrupt(
                "session_store.idempotency_format",
                f"idempotency lookup {path} uses an unsupported format",
            )
        return value

    def _read_snapshot_payload(self, snapshot: Path, *, read_only=False) -> dict[str, Any]:
        try:
            payload = json.loads(snapshot.read_bytes())
        except Exception as exc:
            raise self._corrupt(
                "session_store.corrupt_snapshot",
                f"snapshot {snapshot} contains invalid JSON: {exc}",
            ) from exc
        if not isinstance(payload, dict):
            raise self._corrupt(
                "session_store.corrupt_snapshot",
                f"snapshot {snapshot} must contain a JSON object",
            )
        stored_checksum = payload.get("checksum")
        unsigned = {key: value for key, value in payload.items() if key != "checksum"}
        if stored_checksum != self._checksum(unsigned):
            if not self._matches_legacy_unordered_checksum(payload):
                raise self._corrupt(
                    "session_store.hash_mismatch",
                    f"snapshot {snapshot} checksum mismatch",
                )
            payload["checksum"] = self._checksum(unsigned)
            if not read_only and not getattr(self, "_history_read_only", False):
                self._atomic_json_write(snapshot, payload)
            LOGGER.warning(
                "session.filesystem.checksum_normalized",
                "normalized legacy unordered-collection checksum for decoding",
                snapshot=str(snapshot),
            )
        return payload

    def _read_session_aggregate(self, snapshot: Path) -> tuple[dict[str, Any], int]:
        state, journal_count, _format = self._read_session_aggregate_with_format(
            snapshot
        )
        return state, journal_count

    def _read_session_aggregate_with_format(
        self, snapshot: Path
    ) -> tuple[dict[str, Any], int, str | None]:
        payload = self._read_snapshot_payload(snapshot)
        snapshot_format = payload.get("format")
        try:
            if snapshot_format == self.format_version:
                envelope = SessionSnapshotEnvelope.model_validate(payload)
                state = envelope.state.model_dump(mode="json")
            elif snapshot_format == FILESYSTEM_SESSION_STORE_FORMAT_V3:
                envelope = SessionSnapshotEnvelopeV3.model_validate(payload)
                state = envelope.state
            elif snapshot_format == FILESYSTEM_SESSION_STORE_FORMAT_V2:
                envelope = SessionSnapshotEnvelopeV2.model_validate(payload)
                state = envelope.state
            else:
                raise ValueError(f"unsupported snapshot format {snapshot_format!r}")
        except Exception as exc:
            raise self._corrupt(
                "session_store.corrupt_snapshot",
                f"snapshot {snapshot} contains an invalid schema: {exc}",
            ) from exc
        revision = envelope.current_session_revision
        del envelope, payload
        journal = snapshot.parent / "journal.jsonl"
        if snapshot_format == FILESYSTEM_SESSION_STORE_FORMAT_V2:
            if journal.exists() and any(line.strip() for line in self._journal_lines(journal)):
                raise self._corrupt(
                    "session_store.journal_corrupt",
                    f"v2 snapshot {snapshot} unexpectedly has a journal",
                )
            normalized = self._normalize_snapshot_state(state, snapshot, revision)
            return normalized, 0, snapshot_format
        if not journal.exists():
            normalized = self._normalize_snapshot_state(state, snapshot, revision)
            return normalized, 0, snapshot_format
        complete_count = 0
        for index, line in enumerate(self._journal_lines(journal)):
            if not line.endswith(b"\n"):
                LOGGER.warning(
                    "session.filesystem.incomplete_journal_tail",
                    "ignoring incomplete Session journal tail",
                    journal=str(journal),
                )
                break
            complete_count += 1
            try:
                payload = json.loads(line)
            except Exception as exc:
                raise self._corrupt(
                    "session_store.journal_corrupt",
                    f"journal {journal} record {index + 1} contains invalid JSON: {exc}",
                ) from exc
            if not isinstance(payload, dict):
                raise self._corrupt(
                    "session_store.journal_corrupt",
                    f"journal {journal} record {index + 1} must contain a JSON object",
                )
            stored_checksum = payload.get("checksum")
            unsigned = {
                key: value for key, value in payload.items() if key != "checksum"
            }
            if stored_checksum != self._checksum(unsigned):
                raise self._corrupt(
                    "session_store.hash_mismatch",
                    f"journal {journal} record {index + 1} checksum mismatch",
                )
            try:
                if snapshot_format == FILESYSTEM_SESSION_STORE_FORMAT_V3:
                    mutation = SessionMutationEnvelopeV3.model_validate(payload)
                    delta = mutation.delta
                else:
                    current = SessionMutationEnvelope.model_validate(payload)
                    mutation = current
                    delta = current.mutation.model_dump(mode="json", exclude={"kind"})
            except Exception as exc:
                raise self._corrupt(
                    "session_store.journal_corrupt",
                    f"journal {journal} record {index + 1} contains an invalid schema: {exc}",
                ) from exc
            if mutation.current_session_revision <= revision:
                continue
            if mutation.previous_session_revision != revision:
                raise self._corrupt(
                    "session_store.revision_gap",
                    f"journal {journal} is not revision-contiguous at record {index + 1}",
                )
            self._apply_state_delta(state, delta)
            applied_revision = int(state["sessions"][0]["revision"])
            if applied_revision != mutation.current_session_revision:
                raise self._corrupt(
                    "session_store.revision_mismatch",
                    f"journal {journal} record {index + 1} produced revision {applied_revision}",
                )
            revision = mutation.current_session_revision
        normalized = self._normalize_snapshot_state(state, snapshot, revision)
        return normalized, complete_count, snapshot_format

    def _journal_lines(self, journal: Path):
        try:
            with journal.open("rb") as stream:
                yield from stream
        except OSError as exc:
            raise self._corrupt(
                "session_store.journal_unreadable",
                f"journal {journal} cannot be read: {exc}",
            ) from exc

    def _normalize_snapshot_state(
        self,
        state: dict[str, Any],
        snapshot: Path,
        revision: int,
    ) -> dict[str, Any]:
        # Recovery owns this decoded aggregate. Normalize it in place.
        if state.get("session_format_version") == "sage.session-aggregate/v1":
            state["session_format_version"] = "sage.session-aggregate/v2"
        self._restore_legacy_principal_types(state)
        try:
            typed = SessionAggregateSnapshotV2.model_validate(state)
        except Exception as exc:
            raise self._corrupt(
                "session_store.corrupt_snapshot",
                f"snapshot {snapshot} contains an invalid aggregate: {exc}",
            ) from exc
        value = typed.model_dump(mode="json")
        rows = value.get("sessions", ())
        if len(rows) != 1 or int(rows[0]["revision"]) != revision:
            raise self._corrupt(
                "session_store.revision_mismatch",
                f"snapshot {snapshot} revision does not match its aggregate",
            )
        return value

    @staticmethod
    def _restore_legacy_principal_types(state: dict[str, Any]) -> None:
        """Recover v2/v3 idempotency scope only from matching durable actors."""

        run_rows = state.get("runs", ())
        event_rows = state.get("run_events", {})
        session_rows = state.get("sessions", ())
        start_rows = state.get("start_idempotency", ())
        if (
            not isinstance(run_rows, (list, tuple))
            or not isinstance(event_rows, dict)
            or not isinstance(session_rows, (list, tuple))
            or not isinstance(start_rows, (list, tuple))
        ):
            return
        runs = {
            str(value.get("run_id")): value
            for value in run_rows
            if isinstance(value, dict)
        }
        events = event_rows
        session_owners = [
            value["owner"]
            for value in session_rows
            if isinstance(value, dict) and value.get("owner") is not None
        ]
        for entry in start_rows:
            if not isinstance(entry, dict):
                continue
            if entry.get("principal_type") is not None:
                continue
            candidates: list[dict[str, Any]] = list(session_owners)
            run_id = str(entry.get("run_id", ""))
            run = runs.get(run_id)
            if run is not None:
                context = run.get("request_context")
                if isinstance(context, dict) and isinstance(context.get("actor"), dict):
                    candidates.append(context["actor"])
            candidates.extend(
                value.get("actor")
                for value in events.get(run_id, ())
                if isinstance(value.get("actor"), dict)
            )
            matching_types = {
                str(actor["principal_type"])
                for actor in candidates
                if isinstance(actor, dict)
                and actor.get("principal_type") is not None
                and actor.get("tenant_id") == entry.get("tenant_id")
                and actor.get("principal_id") == entry.get("principal_id")
            }
            if len(matching_types) == 1:
                entry["principal_type"] = matching_types.pop()

    def _write_start_idempotency(self, entry: dict[str, Any], session_id: str) -> None:
        payload = {
            "format": self.format_version,
            "tenant_id": entry.get("tenant_id"),
            "principal_type": entry.get("principal_type"),
            "principal_id": entry["principal_id"],
            "idempotency_key": entry["idempotency_key"],
            "request_digest": entry["request_digest"],
            "session_id": session_id,
            "run_id": entry["run_id"],
        }
        self._atomic_json_write(self._start_idempotency_path(payload), payload)

    def _delete_session_files(
        self, session_id: str, deleted_session_ids: frozenset[str]
    ) -> None:
        with self._filesystem_lock:
            transaction = self._write_transaction(
                "delete", session_id, session_ids=deleted_session_ids
            )
            source = self._session_dir(session_id)
            target = self.trash_root / f"{source.name}-{new_id('delete')}"
            if source.exists():
                source.replace(target)
                self._fsync_directory(source.parent)
            self._remove_start_lookups(deleted_session_ids)
            for deleted_session_id in deleted_session_ids:
                self._location_path(deleted_session_id).unlink(missing_ok=True)
            self._forget_session_summaries(deleted_session_ids)
            if target.exists():
                shutil.rmtree(target)
            transaction.unlink(missing_ok=True)
            self._fsync_directory(self.transactions_root)

    def _write_transaction(
        self,
        operation: str,
        session_id: str,
        *,
        session_ids: frozenset[str] | None = None,
    ) -> Path:
        path = self.transactions_root / f"{new_id('txn')}.json"
        payload: dict[str, Any] = {
            "format": self.format_version,
            "operation": operation,
            "session_id": session_id,
        }
        if session_ids is not None:
            payload["session_ids"] = sorted(session_ids)
        self._atomic_json_write(path, payload)
        return path

    def _recover_transactions(self) -> None:
        for path in sorted(self.transactions_root.glob("*.json")):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                session_id = str(value["session_id"])
                session_ids = {
                    str(candidate)
                    for candidate in value.get("session_ids", (session_id,))
                }
                operation = value["operation"]
            except Exception as exc:
                raise self._corrupt(
                    "session_store.transaction_corrupt",
                    f"transaction intent {path} cannot be read: {exc}",
                ) from exc
            session_dir = self._session_dir(session_id)
            if operation == "create":
                snapshot = session_dir / "state.json"
                if not snapshot.exists() and session_dir.exists():
                    shutil.rmtree(session_dir)
                if not snapshot.exists():
                    self._location_path(session_id).unlink(missing_ok=True)
                else:
                    # The snapshot/journal is the canonical create record.  A
                    # crash can occur before its lookup files are materialized;
                    # rebuild them before retiring the transaction intent so a
                    # retry with the same idempotency key remains exactly-once.
                    state, _journal_count = self._read_session_aggregate(snapshot)
                    for entry in state.get("start_idempotency", ()):
                        self._write_start_idempotency(entry, session_id)
                    self._write_location(session_id, session_dir)
            elif operation == "delete":
                if session_dir.exists():
                    shutil.rmtree(session_dir)
                for candidate in self.trash_root.glob(f"{session_dir.name}-*"):
                    if candidate.is_dir():
                        shutil.rmtree(candidate)
                self._remove_start_lookups(session_ids)
                for deleted_session_id in session_ids:
                    self._location_path(deleted_session_id).unlink(missing_ok=True)
            else:
                raise self._corrupt(
                    "session_store.transaction_operation",
                    f"unknown transaction operation {operation!r}",
                )
            path.unlink(missing_ok=True)

    def _remove_start_lookups(self, session_ids: set[str] | frozenset[str]) -> None:
        for path in self.idempotency_root.glob("*.json"):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            owner = value.get("session_id")
            if isinstance(owner, str) and owner in session_ids:
                path.unlink(missing_ok=True)

    def _derived_path(self, session_id: str, namespace: str, key: str) -> Path:
        return (
            self._session_dir(session_id)
            / "derived"
            / self._safe_segment(namespace)
            / f"{self._safe_segment(key)}.json"
        )

    def _session_dir(self, session_id: str) -> Path:
        location = self._location_path(session_id)
        try:
            return resolve_session_directory(self.sessions_root, session_id)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise self._corrupt(
                "session_store.location_corrupt",
                f"Session location {location} is invalid: {exc}",
            ) from exc

    def _session_dir_for_state(self, session_id: str, state: dict[str, Any]) -> Path:
        current = self._session_dir(session_id)
        if (current / "state.json").is_file():
            return current
        rows = state.get("sessions", ())
        if len(rows) != 1 or rows[0].get("session_id") != session_id:
            raise self._corrupt(
                "session_store.aggregate_corrupt",
                f"state for {session_id!r} does not contain exactly its Session",
            )
        parent_session_id = rows[0].get("parent_session_id")
        if parent_session_id:
            parent_dir = self._session_dir(str(parent_session_id))
            target = (
                parent_dir / "sub_sessions" / self._safe_segment(session_id)
            ).resolve()
        else:
            target = (self.sessions_root / self._safe_segment(session_id)).resolve()
        target.relative_to(self.sessions_root)
        self._write_location(session_id, target)
        return target

    def _location_path(self, session_id: str) -> Path:
        return self.locations_root / f"{self._safe_segment(session_id)}.json"

    def _write_location(self, session_id: str, session_dir: Path) -> None:
        resolved = session_dir.resolve()
        relative = resolved.relative_to(self.sessions_root)
        self._atomic_json_write(
            self._location_path(session_id),
            {
                "format": SESSION_LAYOUT_FORMAT,
                "session_id": session_id,
                "relative_path": relative.as_posix(),
            },
        )

    @staticmethod
    def _safe_segment(value: str) -> str:
        encoded = quote(value, safe="")
        if not encoded or encoded in {".", ".."}:
            encoded = f"value-{hashlib.sha256(value.encode()).hexdigest()}"
        return encoded

    def _start_idempotency_path(self, payload: dict[str, Any]) -> Path:
        parts = [str(payload.get("tenant_id") or "")]
        if "principal_type" in payload:
            parts.append(str(payload.get("principal_type") or ""))
        parts.extend((str(payload["principal_id"]), str(payload["idempotency_key"])))
        identity = "\0".join(parts)
        return (
            self.idempotency_root
            / f"{hashlib.sha256(identity.encode()).hexdigest()}.json"
        )

    @staticmethod
    def _merge_state(target: dict[str, Any], source: dict[str, Any]) -> None:
        for key in (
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
        ):
            target[key].extend(source.get(key, ()))
        for key in ("run_events", "fork_base_events", "steer_inbox"):
            overlap = set(target[key]) & set(source.get(key, {}))
            if overlap:
                raise ValueError(f"duplicate aggregate identities: {sorted(overlap)}")
            target[key].update(source.get(key, {}))

    @classmethod
    def _atomic_json_write(cls, path: Path, payload: dict[str, Any]) -> None:
        cls._atomic_bytes_write(path, cls._canonical_json(payload))

    @classmethod
    def _atomic_bytes_write(cls, path: Path, encoded: bytes) -> None:
        try:
            if path.stat().st_size == len(encoded):
                with path.open("rb") as existing:
                    view = memoryview(encoded)
                    if all(
                        existing.read(1024 * 1024) == view[offset:offset + 1024 * 1024]
                        for offset in range(0, len(encoded), 1024 * 1024)
                    ) and not existing.read(1):
                        return
        except FileNotFoundError:
            pass
        cls._atomic_chunks_write(path, (encoded,))

    @classmethod
    def _atomic_chunks_write(cls, path: Path, chunks) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{new_id('tmp')}")
        try:
            with temporary.open("wb") as stream:
                stream.writelines(chunks)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            cls._fsync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _canonical_json(payload: dict[str, Any]) -> bytes:
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")

    @classmethod
    def _checksum(cls, payload: dict[str, Any]) -> str:
        return f"sha256:{hashlib.sha256(cls._canonical_json(payload)).hexdigest()}"

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        # Windows CRT cannot open directories. File data is fsynced before replace;
        # POSIX additionally persists the directory entry here.
        if os.name == "nt":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _error(code: str, category: ErrorCategory, message: str) -> SageV2Error:
        return SageV2Error(
            RuntimeErrorInfo(
                code=code,
                category=category,
                message=message,
                safe_to_resume=True,
            )
        )

    @staticmethod
    def _corrupt(code: str, message: str) -> SessionStoreCorruptionError:
        return SessionStoreCorruptionError(
            RuntimeErrorInfo(
                code=code,
                category=ErrorCategory.CORRUPT_STATE,
                message=message,
                safe_to_resume=False,
            )
        )


class _FilesystemSessionStoreMeta(type):
    def __getattr__(cls, name: str) -> Any:
        return getattr(_FilesystemSessionState, name)


class FilesystemSessionStore(CoordinatorFacade, metaclass=_FilesystemSessionStoreMeta):
    """Composed durable SessionStore facade.

    Persistence and transactional behavior are owned components rather than a
    public inheritance contract. Private compatibility access is delegated only
    so migration and corruption tooling can inspect the storage adapter.
    """

    plugin_id = "sage.session.filesystem"
    name = "Filesystem SessionStore"
    description = "Compact authoritative checksummed state per Session."

    def __init__(self, *args, **kwargs) -> None:
        object.__setattr__(
            self, "_coordinator", _FilesystemSessionState(*args, **kwargs)
        )

    async def session_directory(self, session_id: str) -> Path:
        """Resolve a persisted Session folder for trusted host export tooling.

        This is a low-level storage capability; hosts must authorize the Session
        through AuthorizedSessionAccess before exposing any files to a caller.
        """
        await self._coordinator.get_session(session_id)
        return await asyncio.to_thread(self._coordinator._session_dir, session_id)

    def start(self, context, dependencies):
        from sagents.v2.runtime.session.plugins import session_storage_providers
        return session_storage_providers(self)


class _SnapshotCodec(_FilesystemSessionState):
    # Reuse the canonical schema/checksum/journal decoder, not writer lifecycle.
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.sessions_root = self.root / "sessions"
        self.locations_root = self.root / ".session-store" / "locations"
        self._history_read_only = True

    def load(self, session_id):
        snapshot = self._session_dir(session_id) / "state.json"
        if not snapshot.is_file():
            return None
        state, _ = self._read_session_aggregate(snapshot)
        rows = state.get("sessions", ())
        if len(rows) != 1 or rows[0]["session_id"] != session_id:
            raise self._corrupt(
                "session_store.path_mismatch",
                "Historical Session identity does not match",
            )
        return state


async def read_session_history(root, session_id, context):
    """Return an authorized in-memory view; never modifies the source files."""
    codec = _SnapshotCodec(root)
    state = await asyncio.to_thread(codec.load, session_id)
    if state is None:
        return None
    view = SessionStoreCoordinator(persistence_can_fail=False)
    view._load_state_locked(state)
    await view.authorize_session_actor(session_id, context)
    references = view._sessions[session_id].attachments
    if references:
        attachment_root = codec._session_dir(session_id) / "attachments"
        if not attachment_root.is_dir():
            raise view._attachment_error(
                "artifact.not_found", "Historical session attachment bytes are missing."
            )
        from sagents.v2.runtime.artifact.plugins.filesystem import (
            FilesystemArtifactStore,
        )

        artifacts = FilesystemArtifactStore(attachment_root)
        for artifact_id, expected in references.items():
            reference, stream = await artifacts.get(artifact_id)
            if reference != expected:
                raise view._attachment_error(
                    "artifact.integrity_failed",
                    "Historical attachment manifest does not match.",
                )
            payload = b"".join([chunk async for chunk in stream])
            view._validate_attachment(expected, payload)
            view._attachment_payloads[(session_id, artifact_id)] = payload
    return view
