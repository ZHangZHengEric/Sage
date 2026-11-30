"""Session history indexing and request-aware retrieval coordination."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from time import perf_counter

from sagents.v2.context import ContextProjection
from sagents.v2.context.summary import verified_summary_prefix_token
from sagents.v2.contracts.items import TextBlock
from sagents.v2.model import ModelMessage
from sagents.v2.runtime.observability.timing import record_framework_phase
from sagents.v2.session_memory.contracts import (
    SessionMemoryHit,
    SessionMemoryProvider,
    SessionMemoryQuery,
    SessionMemoryRecord,
)

_MAX_TRACKED_RUNS = 1_024
_MAX_TRACKED_SESSIONS = 256
_MAX_INDEXED_RECORDS_PER_SESSION = 4_096
_STREAM_SYNC_BATCH = 128


@dataclass(frozen=True)
class _RequestBoundary:
    """What one observed projection allows the next recall to search."""

    session_id: str | None
    historical: frozenset[str]
    source_count: int = 0
    # tool_call_id -> record ids produced by that call, so a search_memory call
    # cannot retrieve its own request.
    calls: dict[str, tuple[str, ...]] = field(default_factory=dict)
    summary_prefix_token: object | None = None
    deferred_count: int = 0
    deferred_ids: frozenset[str] = frozenset()


class SessionMemoryService:
    """Index Session history incrementally and search only declared history.

    Indexing is driven by :meth:`observe_projection`, which the ContextAssembler
    calls once per model request with the canonical Run ledger already in
    memory. Only newly appended records are handed to the provider, so a recall
    costs one provider query instead of a full history rebuild plus a full
    re-sync.
    """

    def __init__(self, provider: SessionMemoryProvider) -> None:
        self.provider = provider
        self._boundaries: OrderedDict[str, _RequestBoundary] = OrderedDict()
        self._deferred_projections = OrderedDict()
        # session_id -> record_id -> content digest already accepted by the
        # provider. Purely an optimisation: losing it re-syncs, never corrupts.
        self._indexed: OrderedDict[str, OrderedDict[str, str]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def observe_deferred_projection(
        self, run_id, projection, *, session_id, source_messages, load_omitted,
    ) -> None:
        """Record request visibility without reading archived messages during inference."""
        async with self._lock:
            previous = self._boundaries.get(run_id)
            if previous is not None and previous.session_id == session_id and previous.deferred_count:
                offset, ids = previous.deferred_count, previous.deferred_ids
            else:
                offset, ids = 0, frozenset()
            if offset:
                self._deferred_projections.pop(run_id, None)
            else:
                self._deferred_projections[run_id] = (session_id, projection, source_messages, load_omitted)
                self._deferred_projections.move_to_end(run_id)
                while len(self._deferred_projections) > _MAX_TRACKED_RUNS:
                    self._deferred_projections.popitem(last=False)
        if offset:
            await self.observe_projection(
                run_id, projection, session_id=session_id, source_messages=source_messages,
                source_offset=offset, deferred_ids=ids,
            )

    async def observe_projection(
        self,
        run_id: str,
        projection: ContextProjection,
        *,
        session_id: str | None = None,
        source_messages: tuple[ModelMessage, ...] = (),
        source_offset: int = 0,
        deferred_ids: frozenset[str] = frozenset(),
    ) -> None:
        prefix_token = verified_summary_prefix_token(run_id, projection.historical_messages)
        previous = self._boundaries.get(run_id)
        if (
            prefix_token is not None
            and previous is not None
            and previous.session_id == session_id
            and previous.summary_prefix_token is prefix_token
        ):
            # Record IDs can depend on provenance that summary hashes exclude.
            # The token identifies the precise verified message objects.
            historical = previous.historical
        else:
            historical = deferred_ids | frozenset(
                self.record_id(message)
                for message in projection.historical_messages
                if message.role not in {"system", "developer"}
            )
        pending: tuple[tuple[SessionMemoryRecord, str], ...] = ()
        known: dict[str, str] | None = None
        async with self._lock:
            previous = self._boundaries.get(run_id)
            append_from = 0
            calls: dict[str, tuple[str, ...]] = {}
            if (
                previous is not None
                and previous.session_id == session_id
                and source_offset <= previous.source_count <= source_offset + len(source_messages)
            ):
                append_from = previous.source_count - source_offset
                calls = previous.calls.copy()
            stream_sync = (
                getattr(self.provider, "sync_stream", None)
                if session_id is not None
                and len(source_messages) - append_from > _STREAM_SYNC_BATCH
                else None
            )
            if callable(stream_sync):
                known = dict(self._indexed.get(session_id, {}))
            else:
                appended = source_messages[append_from:]
                records = (
                    self._records(session_id, appended, start_position=source_offset + append_from)
                    if session_id is not None and appended else ()
                )
                self._remember_calls(calls, records)
                pending = self._unindexed_locked(session_id, records)
        if known is not None:
            assert callable(stream_sync) and session_id is not None
            recent_digests: OrderedDict[str, str] = OrderedDict()

            def records_to_sync():
                added_calls: dict[str, list[str]] = {}
                for start in range(append_from, len(source_messages), _STREAM_SYNC_BATCH):
                    records = self._records(
                        session_id, source_messages[start:start + _STREAM_SYNC_BATCH],
                        start_position=source_offset + start,
                    )
                    for record in records:
                        self._collect_calls(added_calls, record)
                        digest = self._digest(record)
                        if known.get(record.record_id) != digest:
                            recent_digests[record.record_id] = digest
                            recent_digests.move_to_end(record.record_id)
                            if len(recent_digests) > _MAX_INDEXED_RECORDS_PER_SESSION:
                                recent_digests.popitem(last=False)
                            yield record
                self._merge_calls(calls, added_calls)

            started = perf_counter()
            try:
                await stream_sync(records_to_sync())
            finally:
                record_framework_phase("session_memory_sync", perf_counter() - started)
            remembered = recent_digests.items()
        else:
            if pending:
                # A failed provider write does not advance this Run's boundary.
                started = perf_counter()
                try:
                    await self.provider.sync(tuple(record for record, _ in pending))
                finally:
                    record_framework_phase("session_memory_sync", perf_counter() - started)
            remembered = (
                (record.record_id, digest) for record, digest in pending
            )
        boundary = _RequestBoundary(
            session_id=session_id,
            historical=historical,
            source_count=source_offset + len(source_messages),
            calls=calls,
            summary_prefix_token=prefix_token,
            deferred_count=source_offset,
            deferred_ids=deferred_ids,
        )
        async with self._lock:
            self._remember_locked(session_id, remembered)
            current = self._boundaries.get(run_id)
            if (
                current is not None
                and current.session_id == session_id
                and current.source_count > boundary.source_count
            ):
                return
            self._boundaries[run_id] = boundary
            self._boundaries.move_to_end(run_id)
            while len(self._boundaries) > _MAX_TRACKED_RUNS:
                self._boundaries.popitem(last=False)

    async def recall(
        self,
        *,
        run_id: str,
        session_id: str,
        text: str,
        limit: int,
        tool_call_id: str | None = None,
    ) -> tuple[SessionMemoryHit, ...]:
        async with self._lock:
            deferred = self._deferred_projections.get(run_id)
        if deferred is not None and deferred[0] == session_id:
            _, projection, source_messages, load_omitted = deferred
            omitted = await load_omitted()
            await self.observe_projection(
                run_id, projection.model_copy(update={
                    "historical_messages": (*omitted, *projection.historical_messages),
                }), session_id=session_id, source_messages=(*omitted, *source_messages),
            )
            async with self._lock:
                if self._deferred_projections.get(run_id) is deferred:
                    boundary = self._boundaries.get(run_id)
                    if boundary is not None:
                        self._boundaries[run_id] = replace(
                            boundary, deferred_count=len(omitted), deferred_ids=frozenset(
                                self.record_id(message) for message in omitted
                                if message.role not in {"system", "developer"}
                            ),
                        )
                    self._deferred_projections.pop(run_id)
        async with self._lock:
            boundary = self._boundaries.get(run_id)
        # Missing projection and an explicit empty declaration both mean that
        # context projection exposed no searchable history for this request.
        # Session Memory uses the declared boundary, never a ledger diff.
        if (
            boundary is None
            or boundary.session_id != session_id
            or not boundary.historical
        ):
            return ()
        current_call_records = (
            frozenset(boundary.calls.get(tool_call_id, ()))
            if tool_call_id is not None
            else frozenset()
        )
        historical_record_ids = boundary.historical - current_call_records
        if not historical_record_ids:
            return ()
        hits = await self.provider.recall(
            SessionMemoryQuery(
                session_id=session_id,
                run_id=run_id,
                text=text,
                limit=limit,
                included_record_ids=tuple(sorted(historical_record_ids)),
                excluded_record_ids=tuple(sorted(current_call_records)),
            )
        )
        # The SDK owns the boundary even if a backend returns an extra row.
        return tuple(
            hit for hit in hits
            if hit.record.session_id == session_id
            and hit.record.record_id in historical_record_ids
            and hit.record.role not in {"system", "developer"}
        )

    async def forget_session(self, session_id: str) -> None:
        await self.provider.forget_session(session_id)
        async with self._lock:
            self._indexed.pop(session_id, None)
            for run_id, deferred in tuple(self._deferred_projections.items()):
                if deferred[0] == session_id:
                    del self._deferred_projections[run_id]
            for run_id, boundary in tuple(self._boundaries.items()):
                if boundary.session_id == session_id:
                    del self._boundaries[run_id]

    @staticmethod
    def _collect_calls(target: dict[str, list[str]], record: SessionMemoryRecord) -> None:
        for tool_call_id in record.source.get("tool_call_ids", ()):
            target.setdefault(tool_call_id, []).append(record.record_id)

    @staticmethod
    def _merge_calls(target: dict[str, tuple[str, ...]], added: dict[str, list[str]]) -> None:
        for tool_call_id, record_ids in added.items():
            target[tool_call_id] = (*target.get(tool_call_id, ()), *record_ids)

    @classmethod
    def _remember_calls(cls, target: dict[str, tuple[str, ...]], records: Iterable[SessionMemoryRecord]) -> None:
        added: dict[str, list[str]] = {}
        for record in records:
            cls._collect_calls(added, record)
        cls._merge_calls(target, added)

    def _unindexed_locked(
        self, session_id: str | None, records: tuple[SessionMemoryRecord, ...]
    ) -> tuple[tuple[SessionMemoryRecord, str], ...]:
        if session_id is None or not records:
            return ()
        known = self._indexed.get(session_id, {})
        return tuple(
            (record, digest)
            for record in records
            if known.get(record.record_id) != (digest := self._digest(record))
        )

    def _remember_locked(
        self, session_id: str | None, records: Iterable[tuple[str, str]]
    ) -> None:
        if session_id is None:
            return
        known = self._indexed.setdefault(session_id, OrderedDict())
        for record_id, digest in records:
            known[record_id] = digest
            known.move_to_end(record_id)
            while len(known) > _MAX_INDEXED_RECORDS_PER_SESSION:
                known.popitem(last=False)
        self._indexed.move_to_end(session_id)
        while len(self._indexed) > _MAX_TRACKED_SESSIONS:
            self._indexed.popitem(last=False)

    @classmethod
    def _records(
        cls,
        session_id: str,
        messages: tuple[ModelMessage, ...],
        *,
        start_position: int = 0,
    ) -> tuple[SessionMemoryRecord, ...]:
        # ``messages`` is the newly appended suffix of the canonical Run ledger.
        return tuple(
            cls._record(session_id, message, start_position + offset, content)
            for offset, message in enumerate(messages)
            if message.role not in {"system", "developer"} and (content := cls._content(message))
        )

    @staticmethod
    def _digest(record: SessionMemoryRecord) -> str:
        return hashlib.sha256(
            json.dumps(
                record.model_dump(mode="json"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    @classmethod
    def _record(
        cls, session_id: str, message: ModelMessage, position: int, content: str
    ) -> SessionMemoryRecord:
        return SessionMemoryRecord(
            record_id=cls.record_id(message),
            session_id=session_id,
            role=message.role,
            content=content,
            position=position,
            source={
                key: message.metadata[key]
                for key in (
                    "source_session_id",
                    "source_run_id",
                    "source_item_id",
                )
                if key in message.metadata
            }
            | {
                "tool_call_ids": tuple(call.tool_call_id for call in message.tool_calls)
            },
        )

    @staticmethod
    def record_id(message: ModelMessage) -> str:
        item_id = message.metadata.get("source_item_id")
        if isinstance(item_id, str) and item_id:
            return item_id
        encoded = json.dumps(
            message.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return f"message_{hashlib.sha256(encoded).hexdigest()}"

    @staticmethod
    def _content(message: ModelMessage) -> str:
        parts = [
            block.text.strip()
            for block in message.content
            if isinstance(block, TextBlock) and block.text.strip()
        ]
        if message.tool_calls:
            parts.extend(
                f"{call.name} {json.dumps(call.arguments, ensure_ascii=False, sort_keys=True)}"
                for call in message.tool_calls
            )
        return "\n".join(parts).strip()
