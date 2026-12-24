"""Record the logical tool invocation and normalize provider errors."""

from __future__ import annotations

import asyncio
from functools import partial

from sagents.v2.agent.observation_scope import current_agent_observation
from sagents.v2.contracts.errors import (
    ErrorCategory, RuntimeErrorInfo, SageV2Error, error_diagnostic_message, exception_diagnostic_message,
)
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.run_state import RunSnapshot, TERMINAL_RUN_STATES
from sagents.v2.i18n import localize_error
from sagents.v2.tool.contracts import ToolDefinition, ToolExecutionResult


async def capture_tool_execution(
    execute, run, call, context, turn_id, step_id=None, state=None, *,
    definition: ToolDefinition,
) -> tuple[RunSnapshot, ToolExecutionResult | None]:
    observer = current_agent_observation(run.run_id)
    if observer is None:
        return await _execute_tool_and_capture_result(
            execute, run, call, context, turn_id, step_id, state, definition=definition,
        )
    return await observer._observe_tool_call(
        run, call, context, turn_id, step_id, state,
        body=partial(_execute_tool_and_capture_result, execute, definition=definition),
    )


async def _execute_tool_and_capture_result(
    execute, run, call, context, turn_id, step_id=None, state=None, *,
    definition: ToolDefinition,
) -> tuple[RunSnapshot, ToolExecutionResult | None]:
    observer = current_agent_observation(run.run_id)
    try:
        run, result = await execute(
            run, call, context, definition=definition, state=state
        )
        if result is None and run.state in TERMINAL_RUN_STATES:
            # A confirmed cancellation owns the terminal state.
            return run, None
        if (
            not isinstance(result, ToolExecutionResult)
            or result.tool_call_id != call.tool_call_id
            or result.operation_id != call.operation_id
        ):
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="tool.invalid_result",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message="The tool returned no valid result for the dispatched operation. Inspect its status or outputs before considering another execution.",
                    safe_to_resume=True,
                )
            )
    except asyncio.CancelledError:
        # The durable started barrier is sufficient for crash recovery.
        # The batch owner drains every sibling before releasing resources.
        raise
    except SageV2Error as exc:
        if observer is not None:
            observer._log_tool_exception(exc, run, call, turn_id, step_id)
        localized = localize_error(exc.info, context.language)
        result = ToolExecutionResult(
            tool_call_id=call.tool_call_id,
            operation_id=call.operation_id,
            content=(TextBlock(text=error_diagnostic_message(localized)),),
            error=localized,
        )
    except Exception as exc:
        if observer is not None:
            observer._log_tool_exception(exc, run, call, turn_id, step_id)
        localized = localize_error(
            RuntimeErrorInfo(
                code="tool.provider_error",
                category=ErrorCategory.PROVIDER_PERMANENT,
                message=exception_diagnostic_message(exc),
                safe_to_resume=True,
            ),
            context.language,
        )
        result = ToolExecutionResult(
            tool_call_id=call.tool_call_id,
            operation_id=call.operation_id,
            content=(TextBlock(text=error_diagnostic_message(localized)),),
            error=localized,
        )
    # Keep the dispatched contract with the receipt, even when a later step
    # selects a different catalog or restores the ledger from storage.
    metadata = {**result.metadata, "runtime_side_effect_level": definition.side_effect_level.value}
    return run, result.model_copy(update={"metadata": metadata})
