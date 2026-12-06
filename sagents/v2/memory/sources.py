"""Read-only, host-authorized publication feed for durable learning recovery."""
from dataclasses import dataclass
from typing import Protocol

from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.contracts.run_state import RunSnapshot
from sagents.v2.memory.contracts import MemoryScope
from sagents.v2.memory.engine import MemorySource

from sagents.v2.memory.identity import MEMORY_ENGINE_KEY as ENGINE_MARKER
from sagents.v2.memory.plugins._shared.identity import semantic_command_scope


@dataclass(frozen=True)
class MemoryEvidence:
    command: StartRun
    events: tuple[RuntimeEvent, ...]


@dataclass(frozen=True)
class MemorySourcePage:
    sources: tuple[MemorySource, ...]
    cursor: tuple | None


class MemorySourceFeed(Protocol):
    async def targets(self) -> tuple[MemoryScope, ...]: ...
    async def page(self, scope: MemoryScope, *, cursor=None, limit: int = 50) -> MemorySourcePage: ...
    async def read(self, scope: MemoryScope, source: MemorySource) -> MemoryEvidence: ...
    async def authorize(self, scope: MemoryScope, source: MemorySource) -> StartRun: ...


async def read_source_evidence(store, source, command, *, max_events):
    events = await store.read_events(source.run_id, limit=max_events + 1)
    if len(events) > max_events:
        raise ValueError("memory source exceeds the event budget; source is not marked complete")
    return MemoryEvidence(command, events)


@dataclass(frozen=True)
class MemoryPublicationBoundary:
    run: RunSnapshot
    command: StartRun
    root_run: RunSnapshot
    root_command: StartRun
    pending: bool
    publication_id: str
    session_token: str
    root_session_token: str


async def memory_publication_boundary(store, run_id, context):
    """A child cannot publish memory ahead of an unreviewed snapshot ancestor."""
    from sagents.v2.contracts.run_state import SessionConcurrencyMode
    from sagents.v2.contracts.session_commit import SessionCommitProposalStatus
    run = await store.get_run(run_id)
    command = await store.get_start_command(run_id)
    current, current_command = run, command
    visited, pending, identity = set(), False, f"run:{run_id}"
    while True:
        if current.run_id in visited or len(visited) >= 32:
            raise PermissionError("memory source ancestry exceeds its authorization budget")
        visited.add(current.run_id)
        await store.authorize_session_actor(current.session_id, context)
        if current.concurrency_mode == SessionConcurrencyMode.SNAPSHOT_ISOLATED:
            proposals = [p for p in await store.list_session_commit_proposals(current.session_id) if p.source_run_id == current.run_id]
            published = next((p for p in proposals if p.status == SessionCommitProposalStatus.PUBLISHED),None)
            if published is not None:
                if current.run_id == run_id:
                    identity = f"proposal:{published.proposal_id}:{published.published_session_sequence}"
            elif any(p.status == SessionCommitProposalStatus.REJECTED for p in proposals):
                raise PermissionError("memory belongs to a rejected snapshot")
            else:
                pending = True
        origin = current_command.parent_run_id or current_command.background_of_run_id
        if not origin:
            session = await store.get_session(run.session_id)
            root_session = session if current.session_id == run.session_id else await store.get_session(current.session_id)
            return MemoryPublicationBoundary(run,command,current,current_command,pending,identity,
                session.created_at.isoformat(timespec="microseconds"),root_session.created_at.isoformat(timespec="microseconds"))
        current = await store.get_run(origin)
        current_command = await store.get_start_command(current.run_id)


async def published_run_source(store, run_id, context):
    """Derive identity from publication facts, never from creation time."""
    from sagents.v2.contracts.run_state import RunState
    boundary = await memory_publication_boundary(store,run_id,context)
    if boundary.run.state != RunState.COMPLETED or boundary.pending:
        return None
    marker = boundary.command.config.metadata.get(ENGINE_MARKER, {})
    version = "semantic-v1:" + marker["manifest_hash"] if marker.get("manifest_hash") else "semantic-v1"
    run, command = boundary.run, boundary.command
    return MemorySource(session_id=run.session_id, run_id=run_id, publication_id=boundary.publication_id, session_token=boundary.session_token,algorithm_version=version,
                        scope=semantic_command_scope(command, session_id=run.session_id,session_token=boundary.session_token),
                        root_scope=semantic_command_scope(boundary.root_command, session_id=boundary.root_run.session_id,session_token=boundary.root_session_token), root_session_id=boundary.root_run.session_id,
                        root_session_token=boundary.root_session_token,authority_generation=marker.get("authority_generation",0))
