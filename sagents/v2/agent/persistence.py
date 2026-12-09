"""Durable Agent Run commits and reconstruction from the checkpoint and ledger."""

from __future__ import annotations

import hashlib
import json
import os
from contextvars import ContextVar
from dataclasses import dataclass

from sagents.v2.agent.checkpoint_history import CheckpointHistory
from sagents.v2.agent.observed import observe_state_commit
from sagents.v2.agent.state import AgentLoopCheckpointCodec, AgentLoopCheckpointState
from sagents.v2.contracts.checkpoint import Checkpoint, Suspension
from sagents.v2.contracts.common import new_id
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.events import CheckpointEventData, RuntimeEvent, SkillStateEventData, UsageEventData
from sagents.v2.contracts.run_state import RunSnapshot, RunState
from sagents.v2.model.contracts import ModelMessage
from sagents.v2.runtime.framework_phases import measure_framework_phase
from sagents.v2.runtime.lifecycle import DurableRunLifecycle
from sagents.v2.runtime.session.contracts import EventDraft, RunRecoveryState


class LedgerDigest:
    """Extend the canonical checkpoint hash as the active ledger grows."""

    def __init__(self) -> None:
        self.messages: tuple[ModelMessage, ...] = ()
        self.prefix = hashlib.sha256(b"[")
        self.previous_prefix = self.prefix.copy()
        self.previous_count = 0

    def calculate(self, messages: tuple[ModelMessage, ...]) -> str:
        offset = len(self.messages)
        prefix = self.prefix
        if messages is not self.messages:
            common = next(
                (index for index, (previous, current) in enumerate(zip(self.messages, messages))
                 if previous is not current),
                min(offset, len(messages)),
            )
            if common < offset:
                # Model completion may rebuild the assistant message before
                # appending tool results. The prior committed prefix still fits.
                if common >= self.previous_count:
                    prefix = self.previous_prefix
                    offset = self.previous_count
                else:
                    prefix = hashlib.sha256(b"[")
                    offset = 0
        if offset < len(messages):
            # Keep the persisted JSON and hash format byte-for-byte compatible.
            extended = prefix.copy()
            encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            exclude = {"metadata": {"source_session_id", "source_run_id", "source_item_id"}}
            for index in range(offset, len(messages)):
                if index:
                    extended.update(b",")
                extended.update(encoder.encode(messages[index].model_dump(mode="json", exclude=exclude)).encode())
            self.previous_prefix = prefix
            self.previous_count = offset
            prefix = extended
        elif offset < self.previous_count:
            self.previous_prefix = prefix
            self.previous_count = offset
        self.prefix = prefix
        self.messages = messages
        digest = prefix.copy()
        digest.update(b"]")
        return f"sha256:{digest.hexdigest()}"


active_ledger_digest: ContextVar[LedgerDigest | None] = ContextVar("agent_ledger_digest", default=None)


def digest_ledger(messages) -> str:
    """Hash the existing canonical JSON format one message at a time."""
    return (active_ledger_digest.get() or LedgerDigest()).calculate(tuple(messages))


@dataclass(frozen=True)
class InterruptedRunLog:
    checkpoint: Checkpoint | None
    events: tuple[RuntimeEvent, ...]
    saved_state: AgentLoopCheckpointState | None
    delta_only: bool


class AgentRunPersistence:
    def __init__(self, runtime, *, skill_loader, preload_skills, clock):
        self.store = runtime.session_store
        self.lifecycle = DurableRunLifecycle(runtime)
        self.clock = clock
        self.skill_loader = skill_loader if (
            preload_skills or getattr(skill_loader, "run_provider", None) is not None
        ) else None
        self._skill_states: dict[str, dict] = {}
        self.history = CheckpointHistory(
            self.store, write_references=os.environ.get("SAGE_V2_CHECKPOINT_HISTORY_REFERENCES") == "1",
        )

    def release_run(self, run_id: str) -> None:
        self._skill_states.pop(run_id, None)

    async def commit_running(
        self, run, context, drafts, *, expected_states=None, recovery_state=None,
        ledger_digest: str | None = None,
    ) -> RunSnapshot:
        with observe_state_commit(run, drafts):
            snapshot = None
            if self.skill_loader is not None:
                snapshot = await self.skill_loader.snapshot_run(run.run_id)
                if snapshot != self._skill_states.get(run.run_id):
                    drafts = (
                        *drafts,
                        EventDraft(
                            type="skill.state", data=SkillStateEventData(state=snapshot)
                        ),
                    )
            checkpoint = None
            if recovery_state is not None:
                if snapshot is not None:
                    recovery_state = recovery_state.model_copy(
                        update={"skill_state": snapshot}
                    )
                with measure_framework_phase("agent_checkpoint_encode"):
                    encoded = await self.history.encode(
                        run.session_id, recovery_state.model_copy(update={"execution_checkpoint": True}), context,
                        ledger_digest=ledger_digest or digest_ledger(recovery_state.messages),
                    )
                checkpoint = Checkpoint(
                    checkpoint_id=new_id("checkpoint"),
                    checkpoint_codec_version=AgentLoopCheckpointCodec.version,
                    session_id=run.session_id,
                    run_id=run.run_id,
                    run_sequence=run.last_run_sequence + len(drafts) + 1,
                    session_revision=run.accepted_session_revision,
                    state=encoded,
                    resolved_spec_hash=run.resolved_spec_hash,
                    created_at=self.clock(),
                )
                drafts = (
                    *drafts,
                    EventDraft(
                        type="checkpoint.committed",
                        turn_id=recovery_state.turn_id,
                        data=CheckpointEventData(
                            checkpoint_id=checkpoint.checkpoint_id,
                            checkpoint_codec_version=checkpoint.checkpoint_codec_version,
                            run_sequence=checkpoint.run_sequence,
                            session_revision=checkpoint.session_revision,
                        ),
                    ),
                )
            committed = await self.lifecycle.commit(
                run,
                expected_states=expected_states or {RunState.RUNNING},
                new_state=run.state,
                drafts=drafts,
                context=context,
                idempotency_key=new_id("loop_commit"),
                checkpoint=checkpoint,
            )
            if snapshot is not None:
                self._skill_states[run.run_id] = snapshot
            return committed

    async def suspension_records(self, run, state, context, *, reason, interaction_id=None) -> tuple[Checkpoint, Suspension]:
        """Build matching Checkpoint/Suspension records for one atomic commit."""

        if self.skill_loader is not None:
            state = state.model_copy(
                update={
                    "skill_state": await self.skill_loader.snapshot_run(run.run_id),
                }
            )
        checkpoint_id = new_id("checkpoint")
        checkpoint_state = await self.history.encode(
            run.session_id, state.model_copy(update={"execution_checkpoint": False}), context,
            ledger_digest=digest_ledger(state.messages),
        )
        checkpoint = Checkpoint(
            checkpoint_id=checkpoint_id,
            checkpoint_codec_version=AgentLoopCheckpointCodec.version,
            session_id=run.session_id,
            run_id=run.run_id,
            run_sequence=run.last_run_sequence,
            session_revision=run.accepted_session_revision,
            state=checkpoint_state,
            resolved_spec_hash=run.resolved_spec_hash,
            created_at=self.clock(),
        )
        suspension = Suspension(
            suspension_id=new_id("suspension"),
            run_id=run.run_id,
            reason=reason,
            blocking_scope="run",
            checkpoint_id=checkpoint_id,
            checkpoint_sequence=run.last_run_sequence,
            interaction_id=interaction_id,
            resume_policy=(
                "after_interaction_resolution"
                if interaction_id is not None
                else "explicit_resume"
            ),
            requested_at=self.clock(),
        )
        return checkpoint, suspension

    async def restore_skill_state(self, run_id, *, checkpoint_state=None, legacy=False) -> None:
        if self.skill_loader is None:
            return
        snapshot = checkpoint_state
        if snapshot is None:
            events = await self.store.read_events(run_id)
            snapshot = next((event.data.state for event in reversed(events)
                             if event.type == "skill.state" and isinstance(event.data, SkillStateEventData)), None)
        if snapshot is None and legacy:
            # Old suspended Runs never acquire newly configured defaults.
            snapshot = await self.skill_loader.snapshot_run(run_id)
            snapshot.update(preloads_complete=True, history_initialized=True)
        if snapshot is not None:
            await self.skill_loader.restore_run(run_id, snapshot)
            self._skill_states[run_id] = snapshot

    @staticmethod
    def _can_apply_recovery_delta(events) -> bool:
        # These events cannot change the model ledger or settle a tool. A
        # response, interaction, or tool boundary needs canonical replay.
        return all(
            event.type in {"run.started", "step.started"} or isinstance(event.data, UsageEventData)
            for event in events
        )

    async def read_interrupted_log(
        self, run: RunSnapshot, recovered: RunRecoveryState | None, context,
    ) -> InterruptedRunLog:
        run_id = run.run_id
        store = self.store
        read_indexed_events = getattr(store, "read_indexed_run_events", None)
        async def read_current_events(after=0):
            remaining = run.last_run_sequence - after
            if remaining <= 0:
                return ()
            if recovered is not None and callable(read_indexed_events):
                return await read_indexed_events(
                    run_id, run.session_id, after_sequence=after, limit=remaining,
                )
            return await store.read_events(run_id, after_sequence=after, limit=remaining)

        checkpoint = None
        saved_state = None
        delta_only = False
        if run.checkpoint_id is not None:
            checkpoint = recovered.checkpoint if recovered is not None else await store.get_checkpoint(run.checkpoint_id)
            if checkpoint is None:
                raise SageV2Error(RuntimeErrorInfo(
                    code="checkpoint.not_found_for_run", category=ErrorCategory.CONFLICT,
                    message="interrupted Run checkpoint is missing", safe_to_resume=True,
                ))
            if (checkpoint.checkpoint_codec_version == AgentLoopCheckpointCodec.version
                    and checkpoint.state.get("execution_checkpoint") is True
                    and "recovery_run_prefix" in checkpoint.state
                    and checkpoint.run_sequence <= run.last_run_sequence):
                saved_state = await self.history.decode(checkpoint, context)
                events = await read_current_events(checkpoint.run_sequence)
                delta_only = (
                    saved_state.storage_history_base is not None
                    and saved_state.recovery_run_prefix is not None
                    and len(events) == run.last_run_sequence - checkpoint.run_sequence
                    and all(
                        (event.run_id, event.session_id, event.run_sequence) == (run_id, run.session_id, sequence)
                        for sequence, event in enumerate(events, checkpoint.run_sequence + 1)
                    )
                    and self._can_apply_recovery_delta(events)
                )
        if not delta_only:
            events = await read_current_events()
        return InterruptedRunLog(checkpoint, tuple(events), saved_state, delta_only)

    async def restore_running_ledger(
        self, recovery_log: InterruptedRunLog, command, run, context, ledger_rebuilder,
    ):
        checkpoint = recovery_log.checkpoint
        assert checkpoint is not None
        run_id = run.run_id
        events = recovery_log.events
        delta_only = recovery_log.delta_only
        state = recovery_log.saved_state or await self.history.decode(checkpoint, context)
        if delta_only:
            ledger_rebuilder.restore_storage_base(run_id, state.storage_history_base)
            prefix = (*state.storage_history_base, *state.recovery_run_prefix)
        elif state.storage_history_base is not None:
            async def rebuild(command, *, run_id, through_run_sequence=None):
                return await ledger_rebuilder.rebuild_from_storage_base(
                    command, run_id=run_id, base=state.storage_history_base,
                    through_run_sequence=through_run_sequence, events=events,
                )
        else:
            rebuild = ledger_rebuilder.rebuild
            prepare = getattr(ledger_rebuilder, "prepare_rebuild", None)
            if callable(prepare):
                rebuild = await prepare(run_id)
        if not delta_only:
            prefix = await rebuild(
                command, run_id=run_id, through_run_sequence=checkpoint.run_sequence,
            )
        verified_ledger = LedgerDigest()
        if state.ledger_digest != verified_ledger.calculate(prefix):
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="loop.checkpoint_ledger_mismatch",
                    category=ErrorCategory.CORRUPT_STATE,
                    message="canonical Items do not match the running checkpoint ledger",
                    safe_to_resume=False,
                )
            )
        messages = prefix if delta_only else await rebuild(command, run_id=run_id)
        del prefix
        return state, messages, verified_ledger

    async def restore_suspended_ledger(self, state, checkpoint, command, run_id, ledger_rebuilder):
        if state.storage_history_base is not None and state.recovery_run_prefix is not None:
            ledger_rebuilder.restore_storage_base(run_id, state.storage_history_base)
            rebuilt_messages = (*state.storage_history_base, *state.recovery_run_prefix)
        elif state.storage_history_base is None:
            rebuilt_messages = await ledger_rebuilder.rebuild(
                command, run_id=run_id, through_run_sequence=checkpoint.run_sequence,
            )
        else:
            rebuilt_messages = await ledger_rebuilder.rebuild_from_storage_base(
                command, run_id=run_id, base=state.storage_history_base,
                through_run_sequence=checkpoint.run_sequence,
            )
        rebuilt_digest = digest_ledger(rebuilt_messages)
        if state.ledger_digest is not None and state.ledger_digest != rebuilt_digest:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="loop.checkpoint_ledger_mismatch",
                    category=ErrorCategory.CORRUPT_STATE,
                    message=(
                        "canonical Item events do not match the checkpoint ledger "
                        "digest"
                    ),
                    safe_to_resume=False,
                )
            )
        # Old reference checkpoints embedded messages. Prefer canonical events
        # when equivalent, but retain the old payload as a one-time migration
        # fallback if it contains facts (for example old steering input) that
        # were not yet emitted as completed Items.
        if (
            state.state_version == "1"
            and state.messages
            and digest_ledger(state.messages) != rebuilt_digest
        ):
            rebuilt_messages = state.messages
        return state.model_copy(
            update={"messages": rebuilt_messages, "ledger_digest": rebuilt_digest}
        )

