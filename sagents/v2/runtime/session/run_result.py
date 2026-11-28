"""Incremental, backend-neutral projection of a terminal Run ledger."""

from sagents.v2.contracts.errors import ConflictError, ErrorCategory, RuntimeErrorInfo
from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.contracts.items import ArtifactRef, ItemSnapshot, UsageSummary
from sagents.v2.contracts.run_state import EventCursor, RunResult, RunSnapshot, TERMINAL_RUN_STATES


class RunResultBuilder:
    def __init__(self, run: RunSnapshot):
        if run.state not in TERMINAL_RUN_STATES:
            raise ConflictError(RuntimeErrorInfo(
                code="run.result_not_ready", category=ErrorCategory.CONFLICT,
                message=f"run result is unavailable while run is {run.state.value}",
                safe_to_resume=True,
            ))
        self.run = run
        self.items: dict[str, ItemSnapshot] = {}
        self.artifacts: dict[str, ArtifactRef] = {}
        self.input_tokens = self.output_tokens = self.cached_tokens = self.reasoning_tokens = 0
        self.cost: float | None = None
        self.models: dict[str, None] = {}
        self.usage_events = self.reported_usage_events = 0
        self.error: RuntimeErrorInfo | None = None

    def add(self, event: RuntimeEvent) -> None:
        data = event.data
        if data.kind == "item" and data.item is not None:
            self.items[data.item.item_id] = data.item
        elif data.kind == "artifact":
            if event.type == "artifact.deleted":
                self.artifacts.pop(data.artifact.artifact_id, None)
            else:
                self.artifacts[data.artifact.artifact_id] = data.artifact
        elif data.kind == "usage":
            usage = data.usage
            self.usage_events += 1
            self.reported_usage_events += int(usage.reported)
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens
            self.cached_tokens += usage.cached_input_tokens
            self.reasoning_tokens += usage.reasoning_tokens
            if usage.cost is not None:
                self.cost = (self.cost or 0.0) + usage.cost
            self.models.update(dict.fromkeys(usage.models))
        elif event.type == "run.failed" and data.kind == "run":
            self.error = data.error

    def finish(self) -> RunResult:
        return RunResult(
            session_id=self.run.session_id,
            run_id=self.run.run_id,
            outcome=self.run.state,
            final_items=tuple(self.items.values()),
            artifacts=tuple(self.artifacts.values()),
            usage=UsageSummary(
                reported=0 < self.usage_events == self.reported_usage_events,
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                cached_input_tokens=self.cached_tokens,
                reasoning_tokens=self.reasoning_tokens,
                cost=self.cost,
                models=tuple(self.models),
            ),
            error=self.error,
            completed_at=self.run.updated_at,
            final_cursor=EventCursor(run_id=self.run.run_id, run_sequence=self.run.last_run_sequence),
        )
