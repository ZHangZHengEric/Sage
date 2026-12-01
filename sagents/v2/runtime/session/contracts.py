"""Single-Session storage boundary consumed by the SAgents v2 kernel.

The kernel deliberately does not define a global Session catalog. Applications
such as Desktop may maintain their own searchable index from lifecycle events,
while this port remains responsible for authoritative Run/Event/Checkpoint
semantics for a known ``session_id``.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from sagents.v2.runtime.artifact.contracts import ArtifactRef as StoredAttachmentRef

from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass

from sagents.v2.contracts.checkpoint import Checkpoint, Suspension
from sagents.v2.contracts.commands import (
    ReplyInteraction,
    ResumeRun,
    StartRun,
    SteerInboxEntry,
    SteerRun,
)
from sagents.v2.contracts.common import Identifier
from sagents.v2.contracts.events import (
    EventData,
    EventDurability,
    EventSource,
    EventSourceType,
    RuntimeEvent,
)
from sagents.v2.contracts.interactions import (
    InteractionRequest,
    InteractionResolution,
)
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.run_state import (
    EventCursor,
    RunHandle,
    RunResult,
    RunSnapshot,
    RunState,
    SessionSnapshot,
)
from sagents.v2.contracts.session_commit import (
    ProposeSessionCommit,
    PublishSessionCommit,
    RejectSessionCommit,
    SessionCommitProposal,
)
from sagents.v2.runtime.execution.resources import ExecutionResourceRecord
from sagents.v2.runtime.session.child_heads import ChildSessionHeads
from sagents.v2.runtime.session.read_views import SessionReadView


@dataclass(frozen=True, slots=True)
class RunRecoveryState:
    run: RunSnapshot
    command: StartRun | None = None
    checkpoint: Checkpoint | None = None


@dataclass(frozen=True, slots=True)
class SessionEventPage:
    """A bounded canonical page and its consistent Session sequence head."""

    events: tuple[RuntimeEvent, ...]
    total: int
    after_sequence: int


@dataclass(frozen=True, slots=True)
class SessionHistoryMetadata:
    """Small committed head for browsing a Session."""

    session: SessionSnapshot
    latest_run: RunSnapshot | None
    child_session_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SessionToolActivity:
    session_id: str
    run_id: str
    tool_call_id: str
    tool_name: str
    state: str
    session_sequence: int
    paths: tuple[str, ...]


@dataclass(frozen=True)
class EventDraft:
    """Unsequenced event submitted atomically through a :class:`SessionStore`.

    This is part of the storage port rather than any concrete store. Callers
    describe causality and payload while the implementation supplies identity,
    timestamps, sequence numbers, actor, and default source information.
    """

    type: str
    data: EventData
    durability: EventDurability | None = None
    turn_id: Identifier | None = None
    step_id: Identifier | None = None
    item_id: Identifier | None = None
    job_id: Identifier | None = None
    interaction_id: Identifier | None = None
    flow_execution_id: Identifier | None = None
    node_execution_id: Identifier | None = None
    causation_id: Identifier | None = None
    source: EventSource = EventSource(source_type=EventSourceType.RUNTIME)
    ignorable: bool = False


@dataclass(frozen=True)
class RunCreationResult:
    handle: RunHandle
    events: tuple[RuntimeEvent, ...]
    duplicate: bool = False


@dataclass(frozen=True)
class DispatchableRun:
    """Durable execution intent used to rebuild a lost Scheduler queue."""

    run: RunSnapshot
    context: RequestContext


@dataclass(frozen=True)
class CommitResult:
    run: RunSnapshot
    session: SessionSnapshot
    events: tuple[RuntimeEvent, ...]
    duplicate: bool = False


@dataclass(frozen=True)
class SteerClaimResult:
    run: RunSnapshot
    entries: tuple[SteerInboxEntry, ...]
    events: tuple[RuntimeEvent, ...]


class SessionStoreCapabilities(Protocol):
    api_version: Literal["2"]
    transactional_run_events: bool
    transactional_suspension: bool
    durable_across_process_restart: bool
    supports_session_canonical_log: bool
    supports_bounded_subscription: bool


class DerivedStateStore(Protocol):
    """Non-authoritative per-Session cache, deliberately outside SessionStore.

    Values here are projections such as conversation summaries, Skill
    activation, and the dynamic Agent roster. They may be rebuilt from canonical
    Session facts plus configured package/workspace sources; losing or corrupting
    them never deletes a canonical fact. Keeping them off
    :class:`SessionStore` means a new authoritative backend does not have to
    implement a key-value cache to be a valid Run/Event/Checkpoint store, and
    that callers can see from the type which reads are authoritative.

    Storage may still be colocated: the shipped stores satisfy both ports with
    one object, and each reports ``derived_state_authoritative: False``.
    """

    async def get_derived_state(
        self, session_id: str, namespace: str, key: str
    ) -> Any | None: ...

    async def put_derived_state(
        self, session_id: str, namespace: str, key: str, value: Any
    ) -> None: ...

    async def delete_derived_state(
        self, session_id: str, namespace: str, key: str
    ) -> None: ...

    async def forget_session(self, session_id: str) -> None:
        """Remove every derived value owned by a deleted Session."""

        ...


class ConditionalSessionDeletion(Protocol):
    """Optional atomic deletion used by plugins coordinating derived data."""

    async def delete_session(self, session_id: str, *, context: RequestContext,
                             expected_sessions: tuple[SessionSnapshot, ...]) -> None:
        """Check ownership and the prepared tree's incarnations before deleting."""
        ...


class SessionStore(Protocol):
    """Minimum versioned storage port consumed by the v2 Kernel.

    The store is both the Run state store and canonical event sequencer.
    Splitting those duties across independent non-transactional stores would let
    observable events disagree with resumable state.
    """

    api_version: Literal["2"]

    @property
    def capabilities(self) -> Mapping[str, bool | str]: ...

    async def create_run(
        self, command: StartRun, context: RequestContext
    ) -> RunCreationResult: ...

    async def get_run(self, run_id: str) -> RunSnapshot: ...
    async def read_session_views(
        self, session_ids: Collection[str], *, include_events: bool = False,
        run_ids: Collection[str] | None = None, suspended_only: bool = False,
    ) -> dict[str, SessionReadView]:
        """Read up to 200 known Sessions without loading their execution aggregates."""
        ...

    async def managed_session_heads(self, run_id: str) -> tuple[ChildSessionHeads, ...]:
        """Trusted context projection of every direct child's first/latest Run."""
        ...
    async def list_dispatchable_runs(self) -> tuple[DispatchableRun, ...]: ...
    async def has_nonterminal_session_trees(self, session_ids: tuple[str, ...] | list[str]) -> bool:
        """Trusted Host reclamation probe, including suspended/descendant Runs."""
        ...

    async def get_run_result(self, run_id: str) -> RunResult: ...
    async def get_session(self, session_id: str) -> SessionSnapshot: ...
    async def get_start_command(self, run_id: str) -> StartRun: ...
    async def find_start_run(
        self, session_id: str, idempotency_key: str, context: RequestContext
    ) -> tuple[RunSnapshot, StartRun] | None:
        """Find one admitted Run in the caller's start-idempotency scope.

        A key bound to a different Session or principal returns no match.
        """
        ...
    async def get_run_context(self, run_id: str) -> RequestContext: ...

    async def put_attachment(
        self,
        session_id: str,
        *,
        artifact_id: str,
        media_type: str,
        content: AsyncIterator[bytes],
        context: RequestContext,
        metadata: dict | None = None,
    ): ...

    async def get_attachment(
        self, session_id: str, artifact_id: str, *, context: RequestContext
    ) -> tuple[StoredAttachmentRef, AsyncIterator[bytes]]: ...

    async def copy_attachment(
        self,
        source_session_id: str,
        target_session_id: str,
        artifact_id: str,
        *,
        context: RequestContext,
    ): ...

    async def export_session_backup(
        self, session_id: str, *, context: RequestContext
    ) -> dict: ...

    async def restore_session_backup(
        self, backup: dict, *, context: RequestContext
    ): ...
    async def get_checkpoint(self, checkpoint_id: str) -> Checkpoint: ...
    async def get_latest_checkpoint(self, run_id: str) -> Checkpoint: ...
    async def get_suspension(self, suspension_id: str) -> Suspension: ...
    async def get_interaction(self, interaction_id: str) -> InteractionRequest: ...
    async def get_execution_resource(
        self, run_id: str
    ) -> ExecutionResourceRecord | None: ...

    async def list_pending_execution_releases(
        self,
    ) -> tuple[ExecutionResourceRecord, ...]: ...

    async def list_execution_resources(
        self,
    ) -> tuple[ExecutionResourceRecord, ...]: ...

    async def get_interaction_resolution(
        self, interaction_id: str
    ) -> InteractionResolution: ...

    async def authorize_session_actor(
        self, session_id: str, context: RequestContext
    ) -> None:
        """Authorize one actor against the Session's durable owner."""

        ...

    async def delete_session(self, session_id: str) -> None:
        """Delete a Session and every descendant after all Runs are terminal."""

        ...

    async def list_descendant_sessions(
        self, session_id: str
    ) -> tuple[SessionSnapshot, ...]:
        """Return the authoritative child tree below ``session_id``."""

        ...

    async def list_session_runs(self, session_id: str) -> tuple[RunSnapshot, ...]: ...

    async def authorized_run_metadata_page(self, session_ids, context, *, after=None, limit=101, agent_id='', states=()): ...

    async def propose_session_commit(
        self, command: ProposeSessionCommit, context: RequestContext
    ) -> SessionCommitProposal: ...

    async def publish_session_commit(
        self, command: PublishSessionCommit, context: RequestContext
    ) -> SessionCommitProposal: ...

    async def reject_session_commit(
        self, command: RejectSessionCommit, context: RequestContext
    ) -> SessionCommitProposal: ...

    async def get_session_commit_proposal(
        self, proposal_id: str
    ) -> SessionCommitProposal: ...

    async def list_session_commit_proposals(
        self, session_id: str
    ) -> tuple[SessionCommitProposal, ...]: ...

    async def read_session_events(
        self,
        session_id: str,
        *,
        after_sequence: int = 0,
        limit: int | None = None,
    ) -> tuple[RuntimeEvent, ...]: ...

    async def read_events(
        self, run_id: str, *, after_sequence: int = 0, limit: int | None = None
    ) -> tuple[RuntimeEvent, ...]: ...

    async def read_stream_previews(
        self, run_id: str, *, after_preview_sequence: int = 0
    ) -> tuple[RuntimeEvent, ...]: ...

    async def read_fork_base_events(self, run_id: str) -> tuple[RuntimeEvent, ...]: ...

    def subscribe_events(self, cursor: EventCursor) -> AsyncIterator[RuntimeEvent]: ...

    async def publish_stream_preview(
        self,
        *,
        run_id: str,
        expected_revision: int,
        drafts: tuple[EventDraft, ...],
        context: RequestContext,
    ) -> RunSnapshot: ...

    async def commit_model_stream_batch(
        self,
        *,
        run: RunSnapshot,
        drafts: tuple[EventDraft, ...],
        context: RequestContext,
        idempotency_key: str,
    ) -> RunSnapshot: ...

    async def commit_run(
        self,
        *,
        run_id: str,
        expected_revision: int,
        expected_states: Collection[RunState],
        new_state: RunState,
        drafts: tuple[EventDraft, ...],
        context: RequestContext,
        idempotency_key: str,
        checkpoint: Checkpoint | None = None,
        suspension: Suspension | None = None,
        interaction: InteractionRequest | None = None,
    ) -> CommitResult: ...

    async def commit_execution_resource(
        self,
        *,
        record: ExecutionResourceRecord,
        expected_run_revision: int,
        expected_resource_revision: int | None,
        event_type: str,
        context: RequestContext,
        idempotency_key: str,
    ) -> ExecutionResourceRecord: ...

    async def enqueue_steer(
        self, command: SteerRun, context: RequestContext
    ) -> CommitResult: ...

    async def claim_steers(
        self,
        *,
        run_id: str,
        expected_revision: int | None,
        turn_id: str,
        context: RequestContext,
    ) -> SteerClaimResult: ...

    async def resolve_interaction(
        self, command: ReplyInteraction, context: RequestContext
    ) -> CommitResult: ...

    async def request_resume(
        self, command: ResumeRun, context: RequestContext
    ) -> CommitResult: ...
