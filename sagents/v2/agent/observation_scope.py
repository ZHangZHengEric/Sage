"""Run-local hooks shared by preparation, tool execution and state commits."""

from __future__ import annotations

from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sagents.v2.runtime.observability.timing import log_duration

if TYPE_CHECKING:
    from sagents.v2.agent.observed import ObservedRunDriver


@dataclass(slots=True)
class _ObservationScope:
    run_id: str
    driver: ObservedRunDriver | None


_active_observation: ContextVar[_ObservationScope | None] = ContextVar(
    "agent_run_observation", default=None,
)


def current_agent_observation(run_id):
    active = _active_observation.get()
    return active.driver if active is not None and active.run_id == run_id else None


def observe_preparation(run_id, phase, message, *, aggregate_phase=None, **scope):
    observation = current_agent_observation(run_id)
    return log_duration(
        observation._structured_logger() if observation is not None else None,
        "agent.preparation.completed", message, run_id=run_id,
        attributes={"phase": phase}, aggregate_phase=aggregate_phase, **scope,
    ) if observation is not None else nullcontext()


def observe_state_commit(run, drafts):
    observation = current_agent_observation(run.run_id)
    if observation is None:
        return nullcontext()
    logger = observation._structured_logger()
    return log_duration(
        logger, "agent.state.commit", "Agent 状态提交结束",
        run_id=run.run_id, session_id=run.session_id,
        aggregate_phase="agent_state_commit",
        attributes={"event_types": [draft.type for draft in drafts], "revision": run.revision},
    )
