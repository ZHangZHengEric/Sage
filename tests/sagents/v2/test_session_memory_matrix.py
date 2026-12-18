from __future__ import annotations

import asyncio
from contextlib import closing

from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from sagents.v2.session_memory.contracts import SessionMemoryProvider
    from sagents.v2.tool.official.runtime import OfficialToolRuntime

from types import SimpleNamespace

import pytest

from sagents.v2.context import ContextProjection
from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.items import ImageBlock, TextBlock
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.model import ModelMessage, ModelToolCall
from sagents.v2.runtime.extensions.official import builtin_extension_registry
from sagents.v2.session_memory import (
    NoopSessionMemoryProvider,
    SessionMemoryQuery,
    SessionMemoryRecord,
    SessionMemoryService,
    SessionMemoryHit,
    SqliteBm25SessionMemoryProvider,
)
from sagents.v2.tool import ToolCall, ToolInvocation
from sagents.v2.tool.official.memory import MemoryTools


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_sqlite_recall_uses_text_and_the_exact_omitted_boundary(tmp_path, stream):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    service = SessionMemoryService(provider)
    sid, rid = "session", "run"
    old = ModelMessage(
        role="assistant",
        content=(TextBlock(text="historical nebula"), ImageBlock(uri="data:image/png;base64,MediaCanary", mime_type="image/png")),
        tool_calls=(ModelToolCall(tool_call_id="prior", name="lookup", arguments={"private": "ArgumentCanary"}),),
        metadata={"source_item_id": "old"},
    )
    image_only = ModelMessage(
        role="user", content=(ImageBlock(uri="data:image/png;base64,ImageOnlyCanary", mime_type="image/png"),),
        metadata={"source_item_id": "image-only"},
    )
    visible = ModelMessage(
        role="user", content=(TextBlock(text="retained nebula"),),
        metadata={"source_item_id": "retained"},
    )
    await provider.sync((SessionMemoryRecord(
        record_id="outside", session_id=sid, role="user", content="nebula", position=100,
    ),))

    async def load():
        assert not stream
        return old, image_only

    async def batches():
        yield (old,)
        yield (image_only,)

    projection = ContextProjection(messages=(visible,), historical_messages=(visible,), source_message_count=1)
    await service.observe_deferred_projection(
        rid, projection, session_id=sid, source_messages=(visible,), load_omitted=load,
        iter_omitted=batches if stream else None,
    )
    assert service._deferred_projections[rid][1].messages == ()
    assert projection.messages == (visible,)
    hits = await service.recall(run_id=rid, session_id=sid, text="nebula", limit=5)
    assert {hit.record.record_id for hit in hits} == {"old", "retained"}
    assert next(hit.record.content for hit in hits if hit.record.record_id == "old") == "historical nebula"
    boundary = service._boundaries[rid]
    assert boundary.historical == {"retained"}
    assert tuple(boundary.stored_history or ()) == ("old",)

    async def unexpected_reload():
        raise AssertionError("reloaded the durable history after the first recall")

    await service.observe_deferred_projection(
        rid, projection, session_id=sid, source_messages=(visible,), load_omitted=unexpected_reload,
    )
    assert not await service.recall(run_id=rid, session_id=sid, text="ArgumentCanary MediaCanary ImageOnlyCanary", limit=5)
    assert {hit.record.record_id for hit in await service.recall(
        run_id=rid, session_id=sid, text="nebula", limit=5, tool_call_id="prior",
    )} == {"retained"}


@pytest.mark.asyncio
async def test_legacy_tool_terms_cannot_match_in_the_rebuilt_text_index(tmp_path):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    with closing(provider._connect()) as connection, connection:
        connection.execute("CREATE TABLE session_memory_records (session_id TEXT, record_id TEXT)")
        connection.execute(
            "CREATE VIRTUAL TABLE session_memory_fts USING fts5(session_id UNINDEXED, record_id UNINDEXED, search_text)"
        )
        connection.execute("INSERT INTO session_memory_records VALUES ('session', 'old')")
        connection.execute("INSERT INTO session_memory_fts VALUES ('session', 'old', 'LegacyArgumentCanary')")

    service = SessionMemoryService(provider)
    old = ModelMessage(role="user", content=(TextBlock(text="archived text"),), metadata={"source_item_id": "old"})
    projection = ContextProjection(messages=(), historical_messages=(old,), source_message_count=1)
    await service.observe_projection("run", projection, session_id="session", source_messages=(old,))
    assert not await service.recall(run_id="run", session_id="session", text="LegacyArgumentCanary", limit=5)
    assert [hit.record.record_id for hit in await service.recall(
        run_id="run", session_id="session", text="archived", limit=5,
    )] == ["old"]
    await service.forget_session("session")
    with closing(provider._connect()) as connection:
        assert not connection.execute("SELECT 1 FROM session_memory_fts").fetchall()


@pytest.mark.asyncio
async def test_verified_summary_reuses_history_ids_without_losing_provenance(monkeypatch):
    from sagents.v2.context.summary import active_summary_validation, message_digest, reuse_summary_validation

    service = SessionMemoryService(NoopSessionMemoryProvider())
    original = ModelMessage(
        role="user", content=(TextBlock(text="historical text"),),
        metadata={"source_item_id": "original"},
    )
    reconstructed = original.model_copy(update={"metadata": {"source_item_id": "reconstructed"}})
    record_id = service.record_id
    hashed = []

    def track(message):
        hashed.append(message)
        return record_id(message)

    monkeypatch.setattr(service, "record_id", track)

    async def observe(message):
        await service.observe_projection(
            "run",
            ContextProjection(messages=(), historical_messages=(message,), source_message_count=1),
            session_id="session",
        )

    with reuse_summary_validation("run"):
        validation = active_summary_validation.get()
        assert validation is not None
        validation.remember((message_digest(original),), (original,))
        await observe(original)
        await observe(original)
        assert hashed == [original]
        assert service._boundaries["run"].historical == {"original"}

        assert message_digest(original) == message_digest(reconstructed)
        await observe(reconstructed)
        assert hashed == [original, reconstructed]
        assert service._boundaries["run"].historical == {"reconstructed"}


@pytest.mark.asyncio
async def test_sqlite_session_memory_is_incremental_scoped_and_excludable(tmp_path):
    provider = SqliteBm25SessionMemoryProvider(tmp_path / "session-memory")
    old = SessionMemoryRecord(
        record_id="old",
        session_id="session_1",
        role="user",
        content="The historic deployment used a canary release.",
        position=0,
    )
    current = SessionMemoryRecord(
        record_id="current",
        session_id="session_1",
        role="user",
        content="The current deployment also discusses canary release.",
        position=1,
    )
    await provider.sync((old, current))
    await provider.sync((old, current))

    hits = await provider.recall(
        SessionMemoryQuery(
            session_id="session_1",
            run_id="run_1",
            text="canary deployment",
            included_record_ids=("old", "current"),
            excluded_record_ids=("current",),
        )
    )

    assert [hit.record.record_id for hit in hits] == ["old"]
    assert (
        await provider.recall(
            SessionMemoryQuery(
                session_id="session_2",
                run_id="run_2",
                text="canary deployment",
            )
        )
        == ()
    )
    await provider.forget_session("session_1")
    assert (
        await provider.recall(
            SessionMemoryQuery(
                session_id="session_1",
                run_id="run_1",
                text="canary deployment",
            )
        )
        == ()
    )


@pytest.mark.asyncio
async def test_empty_history_skips_sync_and_preserves_later_recall(tmp_path, monkeypatch):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    service = SessionMemoryService(provider)
    message = ModelMessage(role="user", content=(TextBlock(text="nebula"),), metadata={"source_item_id": "item"})

    async def anchor(run_id, *, terminal):
        assert not terminal
        return "session", "created", 0, 0

    async def unexpected():
        pytest.fail("empty prefix read the archive")

    async def observe(historical):
        await service.observe_deferred_projection(
            "run", ContextProjection(messages=(), source_message_count=1, historical_messages=historical),
            session_id="session", source_messages=(message,), load_omitted=unexpected,
            serial_history=(SimpleNamespace(memory_anchor=anchor), ()),
        )

    query = dict(run_id="run", session_id="session", text="nebula", limit=1)
    with monkeypatch.context() as patch:
        patch.setattr(provider, "_connect", lambda: pytest.fail("empty history accessed SQLite"))
        await observe(())
        assert await service.recall(**query) == ()
    # A later context reduction makes the very same message searchable.
    await observe((message,))
    assert [hit.record.record_id for hit in await service.recall(**query)] == ["item"]


@pytest.mark.asyncio
async def test_sqlite_upgrade_realigns_fts_ids_and_keeps_sessions_isolated(tmp_path):
    import sqlite3

    records = [SessionMemoryRecord(session_id=sid, record_id="same", role="user", content=text, position=0)
               for sid, text in (("one", "nebula"), ("two", "saturn"))]
    with closing(sqlite3.connect(tmp_path / "session-memory.sqlite3")) as db, db:
        db.execute("""CREATE TABLE session_memory_text_records(
            session_id TEXT, record_id TEXT, payload_json TEXT, search_text TEXT, position INTEGER,
            PRIMARY KEY(session_id, record_id))""")
        db.execute("""CREATE VIRTUAL TABLE session_memory_text_fts
            USING fts5(session_id UNINDEXED, record_id UNINDEXED, search_text)""")
        for i, record in enumerate(records):
            db.execute("INSERT INTO session_memory_text_records VALUES(?,?,?,?,0)",
                       (record.session_id, record.record_id, record.model_dump_json(), record.content))
            db.execute("INSERT INTO session_memory_text_fts(rowid,session_id,record_id,search_text) VALUES(?,?,?,?)",
                       (2 - i, record.session_id, record.record_id, record.content))

    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    query = SessionMemoryQuery(session_id="one", run_id="run", text="nebula")
    assert [hit.record for hit in await provider.recall(query)] == records[:1]
    await provider.sync((records[0].model_copy(update={"content": "jupiter"}),))
    assert not await provider.recall(query)
    await provider.forget_session("one")
    reopened = SqliteBm25SessionMemoryProvider(tmp_path)
    with closing(reopened._connect()) as db:
        assert [tuple(row) for row in db.execute(
            "SELECT session_id, search_text FROM session_memory_text_fts"
        )] == [("two", "saturn")]
    other = query.model_copy(update={"session_id": "two", "text": "saturn"})
    assert [hit.record for hit in await reopened.recall(other)] == records[1:]


@pytest.mark.asyncio
async def test_sqlite_concurrent_writers_keep_single_search_row(tmp_path):
    providers = [SqliteBm25SessionMemoryProvider(tmp_path) for _ in range(2)]
    record = SessionMemoryRecord(
        record_id="shared", session_id="session", role="tool", content="canary", position=0,
    )
    query = SessionMemoryQuery(session_id="session", run_id="run", text="canary")
    await asyncio.gather(*(provider.sync((record,)) for provider in providers))
    updated = record.model_copy(update={"position": 2})
    await providers[0].sync((updated,))
    assert [hit.record for hit in await providers[1].recall(query)] == [updated]

    edited = updated.model_copy(update={"content": "stable"})
    await asyncio.gather(*(provider.sync((edited,)) for provider in providers))
    assert await providers[0].recall(query) == ()
    hits = await providers[1].recall(query.model_copy(update={"text": "stable"}))
    assert [hit.record for hit in hits] == [edited]


class _RecordingProvider:
    def __init__(self):
        self.recall_queries = []
        self.sync_batches = []

    async def sync(self, records):
        self.sync_batches.append(records)
        self.records = records

    async def recall(self, query):
        self.recall_queries.append(query)
        return ()

    async def forget_session(self, session_id):
        del session_id


@pytest.mark.asyncio
async def test_session_memory_service_returns_only_messages_absent_from_request(
    tmp_path,
):
    old = ModelMessage(
        role="user",
        content=(TextBlock(text="The old release codename was Saturn."),),
        metadata={"source_item_id": "item_old", "source_run_id": "run_old"},
    )
    current = ModelMessage(
        role="user",
        content=(TextBlock(text="What was the release codename?"),),
        metadata={"source_item_id": "item_current", "source_run_id": "run_1"},
    )
    current_search_call = ModelMessage(
        role="assistant",
        content=(),
        tool_calls=(
            ModelToolCall(
                tool_call_id="call_1",
                name="search_memory",
                arguments={"query": "release codename Saturn"},
            ),
        ),
        metadata={"source_item_id": "item_search", "source_run_id": "run_1"},
    )
    ledger = (old, current, current_search_call)
    service = SessionMemoryService(
        SqliteBm25SessionMemoryProvider(tmp_path / "session-memory"),
    )
    await service.observe_projection(
        "run_1",
        ContextProjection(
            messages=(current,),
            historical_messages=(old,),
            estimated_tokens=10,
            source_message_count=2,
        ),
        session_id="session_1",
        source_messages=ledger,
    )

    hits = await service.recall(
        run_id="run_1",
        session_id="session_1",
        text="release codename Saturn",
        limit=5,
        tool_call_id="call_1",
    )
    assert [hit.record.record_id for hit in hits] == ["item_old"]

    await service.observe_projection(
        "run_1",
        ContextProjection(
            messages=(old, current), estimated_tokens=20, source_message_count=2
        ),
        session_id="session_1",
        source_messages=ledger,
    )
    assert (
        await service.recall(
            run_id="run_1",
            session_id="session_1",
            text="release codename Saturn",
            limit=5,
            tool_call_id="call_1",
        )
        == ()
    )


@pytest.mark.asyncio
async def test_session_memory_never_infers_history_when_reducer_declares_none():
    old = ModelMessage(
        role="user",
        content=(TextBlock(text="Visible history"),),
        metadata={"source_item_id": "item_old"},
    )
    current = ModelMessage(
        role="user",
        content=(TextBlock(text="Current question"),),
        metadata={"source_item_id": "item_current"},
    )
    provider = _RecordingProvider()
    service = SessionMemoryService(provider)  # type: ignore[arg-type]

    assert (
        await service.recall(
            run_id="run_1",
            session_id="session_1",
            text="history",
            limit=5,
        )
        == ()
    )
    assert provider.recall_queries == []

    await service.observe_projection(
        "run_1",
        ContextProjection(
            # The old message is absent from the request, but the reducer did
            # not declare it as history. Session Memory must not guess.
            messages=(current,), estimated_tokens=20, source_message_count=2
        ),
        session_id="session_1",
        source_messages=(old, current),
    )

    assert (
        await service.recall(
            run_id="run_1",
            session_id="session_1",
            text="history",
            limit=5,
        )
        == ()
    )
    assert provider.recall_queries == []


@pytest.mark.asyncio
async def test_session_memory_rechecks_backend_hits_against_the_run_boundary():
    def old_item(item_id: str, role: Literal["user", "developer"] = "user"):
        return ModelMessage(
            role=role, content=(TextBlock(text=item_id),),
            metadata={"source_item_id": item_id},
        )

    class UnfilteredProvider(_RecordingProvider):
        async def recall(self, query):
            assert query.included_record_ids == ("valid",)
            return tuple(
                SessionMemoryHit(record=SessionMemoryRecord(
                    record_id=item_id, session_id=session_id, role=role,
                    content=item_id, position=0,
                ), score=1)
                for item_id, session_id, role in (
                    ("valid", "another_session", "user"),
                    ("instruction", "session_1", "developer"),
                    ("visible", "session_1", "user"),
                    ("valid", "session_1", "user"),
                )
            )

    service = SessionMemoryService(UnfilteredProvider())
    visible, valid, instruction = old_item("visible"), old_item("valid"), old_item("instruction", "developer")
    await service.observe_projection(
        "run_1",
        ContextProjection(
            messages=(visible,), historical_messages=(valid, instruction), source_message_count=3,
        ),
        session_id="session_1", source_messages=(valid, instruction, visible),
    )
    hits = await service.recall(run_id="run_1", session_id="session_1", text="any", limit=5)
    assert [(hit.record.session_id, hit.record.record_id) for hit in hits] == [("session_1", "valid")]


class _SessionSearch:
    async def recall(self, **kwargs):
        assert kwargs["tool_call_id"] == "call_1"
        return (
            SessionMemoryHit(
                record=SessionMemoryRecord(
                    record_id="item_old",
                    session_id="session_1",
                    role="user",
                    content="The old release codename was Saturn.",
                    position=0,
                ),
                score=0.8,
            ),
        )


@pytest.mark.asyncio
async def test_search_memory_can_return_session_results_without_long_term_provider():
    invocation = ToolInvocation(
        call=ToolCall(
            tool_call_id="call_1",
            tool_name="search_memory",
            arguments={"query": "release codename"},
            operation_id="operation_1",
            idempotency_key="key_1",
            owner_run_id="run_1",
            owner_agent_id="agent_1",
            owner_session_id="session_1",
        ),
        request_context=RequestContext(
            actor=ActorRef(
                principal_id="user_1",
                principal_type=PrincipalType.USER,
            )
        ),
    )
    result = await MemoryTools(
        cast('OfficialToolRuntime', SimpleNamespace(
            memory_service=None,
            session_memory_service=_SessionSearch(),
        ))
    ).search_memory("release codename", invocation=invocation)

    assert result["long_term_results"] == []
    assert result["results"] == result["session_results"]
    assert result["results"][0]["memory_type"] == "session"


@pytest.mark.parametrize(
    "implementation",
    [NoopSessionMemoryProvider, SqliteBm25SessionMemoryProvider],
)
def test_session_memory_plugin_id_matches_official_registry(implementation):
    registration = builtin_extension_registry().get(implementation.plugin_id)
    assert "session-memory.provider" in {
        offer.capability for offer in registration.descriptor.provides
    }


@pytest.mark.asyncio
async def test_session_memory_indexes_only_new_records_as_history_grows():
    """A growing Session must not re-sync its whole history on every request."""

    provider = _RecordingProvider()
    service = SessionMemoryService(provider)  # type: ignore[arg-type]

    def message(index: int) -> ModelMessage:
        return ModelMessage(
            role="user",
            content=(TextBlock(text=f"turn {index}"),),
            metadata={"source_item_id": f"item_{index}"},
        )

    ledger = (message(0), message(1))
    await service.observe_projection(
        "run_1",
        ContextProjection(
            messages=ledger, estimated_tokens=10, source_message_count=2
        ),
        session_id="session_1",
        source_messages=ledger,
    )
    assert [
        tuple(record.record_id for record in batch) for batch in provider.sync_batches
    ] == [("item_0", "item_1")]

    # Same ledger observed again: nothing changed, so nothing is handed over.
    await service.observe_projection(
        "run_1",
        ContextProjection(
            messages=ledger, estimated_tokens=10, source_message_count=2
        ),
        session_id="session_1",
        source_messages=ledger,
    )
    assert len(provider.sync_batches) == 1

    grown = (*ledger, message(2), message(3))
    await service.observe_projection(
        "run_1",
        ContextProjection(
            messages=grown, estimated_tokens=20, source_message_count=4
        ),
        session_id="session_1",
        source_messages=grown,
    )
    assert tuple(
        record.record_id for record in provider.sync_batches[1]
    ) == ("item_2", "item_3")


@pytest.mark.asyncio
async def test_session_memory_does_not_revisit_an_observed_run_prefix():
    class CountingSessionMemoryService(SessionMemoryService):
        def __init__(self, provider):
            super().__init__(provider)
            self.recorded_batches = []

        def _records(self, session_id, messages, *, start_position=0):
            self.recorded_batches.append(
                (start_position, tuple(message.metadata["source_item_id"] for message in messages))
            )
            return super()._records(
                session_id,
                messages,
                start_position=start_position,
            )

    provider = _RecordingProvider()
    service = CountingSessionMemoryService(cast('SessionMemoryProvider', provider))

    def message(index: int) -> ModelMessage:
        return ModelMessage(
            role="user",
            content=(TextBlock(text=f"turn {index}"),),
            metadata={"source_item_id": f"item_{index}"},
        )

    first = (message(0), message(1))
    await service.observe_projection(
        "run_1",
        ContextProjection(messages=first, estimated_tokens=2, source_message_count=2),
        session_id="session_1",
        source_messages=first,
    )
    await service.observe_projection(
        "run_1",
        ContextProjection(messages=first, estimated_tokens=2, source_message_count=2),
        session_id="session_1",
        source_messages=first,
    )
    grown = (*first, message(2))
    await service.observe_projection(
        "run_1",
        ContextProjection(messages=grown, estimated_tokens=3, source_message_count=3),
        session_id="session_1",
        source_messages=grown,
    )

    assert service.recorded_batches == [
        (0, ("item_0", "item_1")),
        (2, ("item_2",)),
    ]


@pytest.mark.asyncio
async def test_large_sqlite_index_updates_stream_in_one_write(tmp_path, monkeypatch):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    service = SessionMemoryService(provider)
    batch_sizes = []
    writes = []
    records = service._records
    sync = provider._sync

    def track_batch(session_id, messages, *, start_position):
        batch_sizes.append(len(messages))
        return records(session_id, messages, start_position=start_position)

    def track_write(pending):
        writes.append(type(pending))
        return sync(pending)

    monkeypatch.setattr(service, "_records", track_batch)
    monkeypatch.setattr(provider, "_sync", track_write)
    ledger = tuple(
        ModelMessage(
            role="user",
            content=(TextBlock(text="Orion checksum" if index == 129 else f"message {index}"),),
            metadata={"source_item_id": f"item_{index}"},
        )
        for index in range(400)
    )
    projection = ContextProjection(
        messages=ledger[-1:], historical_messages=ledger[:-1], source_message_count=len(ledger),
    )
    await service.observe_projection("run", projection, session_id="session", source_messages=ledger)
    hits = await service.recall(run_id="run", session_id="session", text="Orion", limit=1)
    assert [hit.record.record_id for hit in hits] == ["item_129"]
    assert hits[0].record.position == 129
    assert batch_sizes == [128, 128, 128, 16]
    assert len(writes) == 1 and writes[0] is not tuple
    await service.observe_projection("run", projection, session_id="session", source_messages=ledger)
    assert batch_sizes == [128, 128, 128, 16]
    assert len(writes) == 1


@pytest.mark.parametrize(("text", "expected"), [
    ("A, ORION! _x 7 42", ["orion", "_x", "42"]),
    ("Café Æ 42", ["café", "42"]),
    ("北海hello2中 café 7 42", ["北", "海", "中", "hello", "café", "42"]),
])
def test_bm25_fast_tokenization_preserves_mixed_script_terms(text, expected):
    from sagents.v2.tokenization import tokenize_bm25

    assert tokenize_bm25(text) == expected


@pytest.mark.asyncio
async def test_sqlite_stream_write_rolls_back_if_record_generation_fails(tmp_path):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)

    def faulty_records():
        yield SessionMemoryRecord(
            record_id="old", session_id="session", role="user", content="Orion", position=0,
        )
        raise ValueError("historical record could not be read")

    with pytest.raises(ValueError, match="historical record could not be read"):
        await provider.sync_stream(faulty_records())
    assert not await provider.recall(SessionMemoryQuery(session_id="session", run_id="run", text="Orion"))


@pytest.mark.asyncio
async def test_session_memory_indexes_through_the_context_assembler(tmp_path):
    """The assembler is the only production indexing trigger; prove it feeds it."""

    from sagents.v2.context import ContextBudget, DefaultContextAssembler

    old = ModelMessage(
        role="user",
        content=(TextBlock(text="The old release codename was Saturn."),),
        metadata={"source_item_id": "item_old"},
    )
    current = ModelMessage(
        role="user",
        content=(TextBlock(text="Remind me of the codename."),),
        metadata={"source_item_id": "item_current"},
    )

    class _DroppingReducer:
        """Stand in for a reducer that evicts the oldest turn from the request."""

        async def reduce(self, messages, budget, *, scope=None):
            del budget, scope
            kept = tuple(m for m in messages if m.metadata.get("source_item_id") != "item_old")
            return ContextProjection(
                messages=kept,
                historical_messages=(old,),
                estimated_tokens=1,
                source_message_count=len(messages),
            )

    class _Reader:
        async def get_run(self, run_id):
            del run_id
            return SimpleNamespace(
                run_id="run_1",
                session_id="session_1",
                concurrency_mode=None,
                base_session_sequence=0,
            )

    service = SessionMemoryService(
        SqliteBm25SessionMemoryProvider(tmp_path / "session-memory")
    )
    assembler = DefaultContextAssembler(
        budget=ContextBudget(max_input_tokens=1_000),
        reducer=_DroppingReducer(),  # type: ignore[arg-type]
        history_reader=_Reader(),  # type: ignore[arg-type]
        projection_observer=service,
    )
    command = StartRun(
        agent_id="agent_1",
        input=(InputItem(role="user", content=current.content),),
        resolved_spec_hash="sha256:test",
        idempotency_key="start-assembler",
    )

    await assembler.prepare_projection(command, (old, current), run_id="run_1")

    hits = await service.recall(
        run_id="run_1",
        session_id="session_1",
        text="release codename Saturn",
        limit=5,
    )
    assert [hit.record.record_id for hit in hits] == ["item_old"]


@pytest.mark.asyncio
async def test_terminal_index_resumes_from_durable_boundary_and_preserves_recall(tmp_path):
    sid = "durable-index"

    def message(i):
        return ModelMessage(
            role="assistant", content=(TextBlock(text=f"Saturn release {i}"),),
            metadata={"source_run_id": str(i), "source_item_id": f"id-{i}"},
            tool_calls=(ModelToolCall(tool_call_id="self", name="search", arguments={}),) if i == 2 else (),
        )

    entered, resume = asyncio.Event(), asyncio.Event()
    reads = []

    class History:
        async def memory_anchor(self, rid, *, terminal):
            end = int(rid)
            return sid, "created", end - 1, end if terminal else end - 1

        async def iter_serial_messages(self, session, after, through):
            reads.append((after, through))
            if after == 0:
                entered.set()
                await resume.wait()
            for i in range(after + 1, through + 1):
                yield (message(i),)

    history = History()

    async def unexpected():
        raise AssertionError("replayed historical messages instead of using the index")

    async def observe(service, rid):
        retained = (message(int(rid) - 1),)
        await service.observe_deferred_projection(
            rid, ContextProjection(messages=retained, source_message_count=1),
            session_id=sid, source_messages=retained, load_omitted=unexpected,
            serial_history=(history, retained),
        )

    service = SessionMemoryService(SqliteBm25SessionMemoryProvider(tmp_path))
    await observe(service, "4")
    service.schedule_history_index("4", history)
    await asyncio.wait_for(entered.wait(), timeout=3)
    assert not service._index_jobs[sid].done()
    recall = asyncio.create_task(service.recall(run_id="4", session_id=sid, text="Saturn", limit=1,
                                                tool_call_id="self"))
    resume.set()
    hits = await recall
    assert [hit.record.record_id for hit in hits] == ["id-1"]
    assert reads == [(0, 3), (3, 4)]
    assert not service._index_jobs
    reopened = SessionMemoryService(SqliteBm25SessionMemoryProvider(tmp_path))
    await observe(reopened, "5")
    reopened.schedule_history_index("5", history)
    await reopened._index_jobs[sid]
    assert reads == [(0, 3), (3, 4), (4, 5)]
    hits = await reopened.recall(run_id="5", session_id=sid, text="Saturn", limit=5)
    assert {h.record.record_id for h in hits} == {"id-1", "id-2", "id-3"}
    assert len(reads) == 3
    # An older projection cannot see retained or subsequently indexed messages.
    old = await service.recall(run_id="4", session_id=sid, text="Saturn", limit=5)
    assert {h.record.record_id for h in old} == {"id-1", "id-2"}
    await reopened.forget_session(sid)
    assert not await service.recall(run_id="4", session_id=sid, text="Saturn", limit=5)


@pytest.mark.asyncio
async def test_index_pages_unpublished_until_complete_and_fenced_on_delete(tmp_path):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    sid = "interrupted-index"
    cursor = provider.progress(sid, "created", 10)
    record = SessionMemoryRecord(session_id=sid, record_id="old", role="user", content="canary", position=0)
    assert provider.append_page(sid, cursor, 0, ("m",), (record,))
    restarted = SqliteBm25SessionMemoryProvider(tmp_path)
    assert restarted.progress(sid, "created", 10) == cursor
    query = SessionMemoryQuery(session_id=sid, run_id="run", text="canary")
    assert not await restarted.recall_prefix(query, (cursor[0], 1), None)
    assert restarted.append_page(sid, cursor, 0, ("m",), (record,), publish=10)
    assert not provider.append_page(sid, cursor, 1, (), (), publish=20)
    assert len(await restarted.recall_prefix(query, (cursor[0], 1), None)) == 1
    previous = restarted.progress(sid, "created", 20)
    await restarted.forget_session(sid)
    assert restarted.progress(sid, "new", 10)[0] != previous[0]
    assert not provider.append_page(sid, previous, 1, (), (), publish=20)


@pytest.mark.asyncio
async def test_concurrent_backfill_retry_preserves_another_workers_staged_pages(tmp_path):
    first = SqliteBm25SessionMemoryProvider(tmp_path)
    other = SqliteBm25SessionMemoryProvider(tmp_path)
    sid = "overlap"
    cursor = first.progress(sid, "created", 20)
    records = tuple(SessionMemoryRecord(
        session_id=sid, record_id=str(i), role="assistant", content="Saturn", position=i,
    ) for i in range(2))
    assert first.append_page(sid, cursor, 0, ("a", "b"), records)
    assert other.append_page(sid, cursor, 0, ("a",), records[:1])
    assert first.append_page(sid, cursor, 2, (), (), publish=20)
    assert not other.append_page(sid, cursor, 1, (), (), publish=10)
    assert first.prefix_members(sid, (cursor[0], 2), {"0", "1"}) == {"0", "1"}


@pytest.mark.asyncio
async def test_sqlite_terminal_batch_shares_one_commit_but_isolates_failures(tmp_path, monkeypatch):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    sessions = ("a", "b", "c", "d")
    for sid in sessions:
        provider.progress(sid, "created", 0)
    batches = []
    write = provider._write_terminals

    def capture(batch):
        batches.append(len(batch))
        return write(batch)

    monkeypatch.setattr(provider, "_write_terminals", capture)

    def project(sid, start):
        if sid == "b":
            raise ValueError("projection failed")
        return ("m",), (SessionMemoryRecord(
            record_id="one", session_id=sid, role="assistant", content="Saturn", position=start,
        ),)

    results = await asyncio.gather(*(
        provider.index_terminal(sid, "created", 0, 10, lambda start, sid=sid: project(sid, start))
        for sid in sessions
    ), return_exceptions=True)
    assert batches == [4]
    assert isinstance(results[1], ValueError)
    assert results[0] is results[2] is results[3] is True
    assert [provider.progress(sid, "created", 10)[1] for sid in sessions] == [10, 0, 10, 10]
    pending = asyncio.create_task(provider.index_terminal("a", "created", 10, 20, lambda start: project("a", start)))
    await asyncio.sleep(0)
    await provider.forget_session("a")
    assert not await pending
    assert not await provider.recall(SessionMemoryQuery(session_id="a", run_id="r", text="Saturn"))


@pytest.mark.asyncio
async def test_wal_writer_reused_and_pending_batch_drained_on_close(tmp_path):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    provider.progress("sid", "created", 0)
    assert await provider.index_terminal("sid", "created", 0, 5, lambda _: ((), ()))
    writer = provider._writer
    assert writer is not None
    assert await provider.index_terminal("sid", "created", 5, 10, lambda _: ((), ()))
    assert provider._writer is writer
    job = asyncio.create_task(provider.index_terminal("sid", "created", 10, 15, lambda _: ((), ())))
    await asyncio.sleep(0)
    await provider.close()
    assert await job
    assert provider._writer is None and not provider._flushes
    assert SqliteBm25SessionMemoryProvider(tmp_path).progress("sid", "created", 15)[1] == 15


@pytest.mark.asyncio
async def test_repeated_keys_keep_fts_rowid_across_vacuum_and_metadata_changes(tmp_path):
    provider = SqliteBm25SessionMemoryProvider(tmp_path)
    first = SessionMemoryRecord(session_id="one", record_id="same", role="user", content="old", position=0)
    last = first.model_copy(update={"content": "new"})
    await provider.sync((first.model_copy(update={"session_id": "other"}), first, last))
    await provider.forget_session("other")
    with closing(provider._connect()) as db:
        rowid, = db.execute("SELECT fts_id FROM session_memory_text_records").fetchone()
        db.execute("VACUUM")
        with db:
            moved = last.model_copy(update={"position": 7})
            provider._write_records(db, (moved, moved))
            assert db.total_changes == 1
    final = moved.model_copy(update={"content": "nebula"})
    await provider.sync((final,))
    with closing(provider._connect()) as db:
        assert [tuple(row) for row in db.execute(
            "SELECT rowid, search_text FROM session_memory_text_fts"
        )] == [(rowid, "nebula")]
    query = SessionMemoryQuery(session_id="one", run_id="run", text="nebula")
    assert [hit.record for hit in await provider.recall(query)] == [final]
