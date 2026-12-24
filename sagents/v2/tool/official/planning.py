"""Decorator-backed V2 planning and turn-control tools."""

from __future__ import annotations

from typing import Any, Literal

from sagents.v2.goal.contracts import GoalBlock
from sagents.v2.i18n import tr
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.tool import SideEffectLevel, ToolInvocation, tool
from sagents.v2.tool.official.runtime import OfficialToolRuntime


_TODO_STATUSES = {"pending", "in_progress", "completed"}

_TODO_WRITE_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "tasks": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "content": {"type": "string", "minLength": 1},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "in_progress", "completed"],
                    },
                    "conclusion": {"type": "string"},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        "session_id": {"type": "string"},
    },
    "required": ["tasks", "session_id"],
    "additionalProperties": False,
}


def _not_executed(message: str) -> SageV2Error:
    return SageV2Error(RuntimeErrorInfo(
        code="tool.arguments_invalid", category=ErrorCategory.VALIDATION,
        message=message, metadata={"side_effect_state": "not_applied"}, safe_to_resume=True,
    ))


class PlanningTools:
    def __init__(self, runtime: OfficialToolRuntime) -> None:
        self.runtime = runtime

    @tool(
        description="Replace the current structured task list.",
        input_schema=_TODO_WRITE_INPUT_SCHEMA,
        side_effect_level=SideEffectLevel.WRITE,
        plan_safe=True,
    )
    async def todo_write(
        self,
        tasks: list[dict[str, Any]],
        session_id: str,
        invocation: ToolInvocation,
    ) -> dict[str, Any]:
        current = await self.runtime.load_todos(invocation, session_id=session_id)
        task_map = {str(value.get("id")): dict(value) for value in current}
        added = 0
        updated = 0
        for index, task in enumerate(tasks):
            if not isinstance(task, dict):
                raise _not_executed(f"task {index} must be an object")
            identifier = str(task.get("id") or "").strip()
            if not identifier:
                raise _not_executed(f"task {index} requires id")
            existing = task_map.get(identifier)
            if existing is None:
                content = task.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise _not_executed(f"new task {identifier} requires content")
                existing = {
                    "id": identifier,
                    "content": content,
                    "status": "pending",
                }
                added += 1
            else:
                updated += 1
            for field in ("content", "status", "conclusion"):
                if field in task:
                    existing[field] = task[field]
            status = str(existing.get("status") or "pending").lower()
            if status not in _TODO_STATUSES:
                raise _not_executed(f"task {identifier} has invalid status {status!r}")
            existing["status"] = status
            task_map[identifier] = existing
        normalized = list(task_map.values())
        active = sum(value.get("status") == "in_progress" for value in normalized)
        if active > 1:
            raise _not_executed("only one task may be in_progress")
        path = await self.runtime.save_todos(
            normalized, invocation, session_id=session_id
        )
        return {
            "status": "success",
            "tasks": normalized,
            "path": path,
            "added": added,
            "updated": updated,
        }

    @tool(
        description="Read the current structured task list.",
        side_effect_level=SideEffectLevel.READ,
    )
    async def todo_read(
        self,
        session_id: str,
        invocation: ToolInvocation,
    ) -> dict[str, Any]:
        return {
            "status": "success",
            "tasks": await self.runtime.load_todos(invocation, session_id=session_id),
        }

    @tool(
        description=(
            "Submit the single free-form goal for this Run. In Plan mode, put the "
            "complete proposed Plan in content for user approval. In Goal mode, put "
            "the complete direct goal in content before substantive execution."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string", "minLength": 1},
                "session_id": {"type": ["string", "null"]},
            },
            "required": ["content", "session_id"],
            "additionalProperties": False,
        },
        strict=True,
        plan_safe=True,
    )
    async def goal_submit(
        self,
        content: str,
        invocation: ToolInvocation,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        goals = self.runtime.goal_state_service
        if goals is None:
            raise RuntimeError("goal state service is unavailable")
        run_id = invocation.call.owner_run_id
        is_plan = await goals.is_plan_mode(run_id)
        is_goal = await goals.is_goal_mode(run_id)
        if not (is_plan or is_goal):
            raise ValueError("goal_submit is available only in plan or goal mode")
        existing = await goals.get(invocation.call.owner_run_id)
        if existing is not None:
            raise ValueError("this Run already has a goal")
        normalized = content.strip()
        if not normalized:
            raise ValueError("goal content must not be empty")
        return {
            "status": "approved" if is_plan else "active",
            "content": normalized,
            "source": "plan" if is_plan else "direct",
        }

    @tool(
        description=(
            "Complete the active goal after independently verifying every acceptance "
            "criterion. A goal-mode Run cannot finish successfully until this Tool "
            "succeeds. After success, send a concise user-facing summary of the "
            "deliverables, actual verification, and remaining limitations."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "summary": {"type": "string", "minLength": 1},
                "session_id": {"type": ["string", "null"]},
            },
            "required": ["summary", "session_id"],
            "additionalProperties": False,
        },
        strict=True,
    )
    async def goal_complete(
        self,
        summary: str,
        invocation: ToolInvocation,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        goals = self.runtime.goal_state_service
        if goals is None:
            raise RuntimeError("goal state service is unavailable")
        if not await goals.is_goal_mode(invocation.call.owner_run_id):
            raise ValueError("goal_complete is available only in goal mode")
        state = await goals.get(invocation.call.owner_run_id)
        if state is None:
            raise ValueError("call goal_submit before goal_complete")
        if state.blocked:
            raise ValueError("a blocked goal cannot be completed")
        if state.completed:
            return {
                "status": "completed",
                "content": state.content,
                "summary": state.completion_summary,
                "already_completed": True,
                "next_step": tr(
                    "goal.explanation_required", invocation.request_context.language
                ),
            }
        normalized = summary.strip()
        if not normalized:
            raise ValueError("completion summary must not be empty")
        return {
            "status": "completed",
            "content": state.content,
            "summary": normalized,
            "already_completed": False,
            "next_step": tr(
                "goal.explanation_required", invocation.request_context.language
            ),
        }

    @tool(
        description=(
            "Stop an active goal without claiming completion after three consecutive "
            "checks confirm the same unavoidable blocker and no meaningful progress. "
            "Preserve partial results and explain what would allow work to resume."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "reason": {"type": "string", "minLength": 1},
                "attempted_alternatives": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "remaining_work": {"type": "string", "minLength": 1},
                "resume_conditions": {"type": "string", "minLength": 1},
                "session_id": {"type": ["string", "null"]},
            },
            "required": [
                "reason", "attempted_alternatives", "remaining_work",
                "resume_conditions", "session_id",
            ],
            "additionalProperties": False,
        },
        strict=True,
    )
    async def goal_blocked(
        self,
        reason: str,
        attempted_alternatives: list[str],
        remaining_work: str,
        resume_conditions: str,
        invocation: ToolInvocation,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        goals = self.runtime.goal_state_service
        if goals is None:
            raise RuntimeError("goal state service is unavailable")
        run_id = invocation.call.owner_run_id
        if not await goals.is_goal_mode(run_id):
            raise ValueError("goal_blocked is available only in goal mode")
        state = await goals.get(run_id)
        if state is None:
            raise ValueError("call goal_submit before goal_blocked")
        if state.completed or state.blocked:
            raise ValueError("goal_blocked requires an active goal")
        blocker = GoalBlock(
            reason=reason,
            attempted_alternatives=tuple(attempted_alternatives),
            remaining_work=remaining_work,
            resume_conditions=resume_conditions,
        )
        return {"status": "blocked", **blocker.model_dump(mode="json")}

    @tool(
        description=(
            "Control what happens after the current model response. First write "
            "the user-facing result, question, or blocker explanation, then call "
            "this tool in the same response. task_done completes the Run; "
            "need_user_input and blocked suspend it for a user reply; "
            "continue_work starts another Agent step; failed ends the Run as "
            "failed."
        ),
    )
    async def turn_status(
        self,
        status: Literal[
            "task_done",
            "need_user_input",
            "blocked",
            "continue_work",
            "failed",
        ],
        note: str | None = None,
        session_id: str | None = None,
        invocation: ToolInvocation | None = None,
    ) -> dict[str, Any]:
        del session_id
        run_id = invocation.call.owner_run_id if invocation is not None else "unknown"
        value = {"status": status, "note": note}
        self.runtime.set_turn_status(run_id, value)
        return value

    @tool(description="Activate exact Tool names for the current Run.")
    async def tool_expand_tools(
        self,
        tool_names: list[str],
        session_id: str | None = None,
        invocation: ToolInvocation | None = None,
    ) -> dict[str, Any]:
        del session_id
        run_id = invocation.call.owner_run_id if invocation is not None else "unknown"
        return await self.runtime.expand_tools(run_id, tool_names)
