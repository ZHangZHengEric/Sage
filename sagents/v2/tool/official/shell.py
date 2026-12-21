"""Decorator-backed V2 shell tools."""

from __future__ import annotations

import json
from typing import Any
from sagents.v2.contracts.errors import SageV2Error, errors_before_side_effect
from sagents.v2.contracts.items import JsonBlock
from sagents.v2.contracts.principals import RequestContext

from sagents.v2.tool import (
    CancelSemantics, ReconcileResult, ReconcileState, SideEffectLevel,
    ToolCall, ToolExecutionResult, ToolInvocation, tool,
)
from sagents.v2.tool.official.runtime import OfficialToolRuntime


class ShellTools:
    def __init__(self, runtime: OfficialToolRuntime) -> None:
        self.runtime = runtime

    async def release_run(self, run_id: str) -> None:
        """Run 到终态：终止它名下还没结束的 shell job（进程组一起收）。"""

        await self.runtime.release_run(run_id)

    # 等待 shell job 是可协作取消的：Run 被取消/暂停时引擎中断等待，job 本身
    # 继续跑（暂停后还能 await_shell），直到 Run 终态由 release_run 统一终止。
    @tool(
        description=(
            "Execute a shell command in the workspace. block_until_ms=0 runs "
            "in the background and returns a task_id."
        ),
        side_effect_level=SideEffectLevel.WRITE,
        requires_approval=True,
        supports_reconciliation=True,
        cancel_semantics=CancelSemantics.COOPERATIVE,
    )
    async def execute_shell_command(
        self,
        command: str,
        invocation: ToolInvocation,
        workdir: str | None = None,
        block_until_ms: int = 30000,
        env_vars: str | None = None,
        approval_id: str | None = None,
        sandbox_approval_mode: str | None = None,
        command_policy: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del approval_id, sandbox_approval_mode, command_policy, session_id
        environment: dict[str, str] = {}
        with errors_before_side_effect("tool.arguments_invalid"):
            if env_vars:
                parsed = json.loads(env_vars)
                if not isinstance(parsed, dict) or not all(
                    isinstance(key, str) and isinstance(value, str)
                    for key, value in parsed.items()
                ):
                    raise ValueError("env_vars must be a JSON object of string values")
                environment = parsed
        return await self.runtime.shell(
            command,
            invocation,
            workdir=workdir,
            env_vars=environment,
            block_until_ms=max(0, block_until_ms),
        )

    async def reconcile_execute_shell_command(
        self, call: ToolCall, context: RequestContext
    ) -> ReconcileResult:
        """Read the original Job only, including after a worker restart."""
        unknown = ReconcileResult(operation_id=call.operation_id, state=ReconcileState.UNKNOWN)
        lookup = getattr(self.runtime.job_runtime, "find_job_id", None)
        if lookup is None or call.owner_run_id != self.runtime.sandbox.ref.owner_run_id:
            return unknown
        job_id = await lookup(
            owner_run_id=call.owner_run_id, kind="official.shell",
            idempotency_key=call.idempotency_key,
        )
        if not job_id:
            return unknown
        try:
            receipt = await self.runtime.await_shell(job_id, block_until_ms=0)
        except SageV2Error as exc:
            if exc.info.code in {"job.not_found", "job.worker_lost", "job.output_missing"}:
                return unknown
            raise
        if receipt["status"] != "completed":
            return unknown
        return ReconcileResult(
            operation_id=call.operation_id, state=ReconcileState.SUCCEEDED,
            result=ToolExecutionResult(
                tool_call_id=call.tool_call_id, operation_id=call.operation_id,
                content=(JsonBlock(value=receipt),), metadata={"job_id": job_id},
            ),
        )

    @tool(
        description="Wait for a background shell task and read its output.",
        cancel_semantics=CancelSemantics.COOPERATIVE,
    )
    async def await_shell(
        self,
        task_id: str,
        block_until_ms: int = 600000,
        pattern: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        return await self.runtime.await_shell(
            task_id,
            block_until_ms=max(0, block_until_ms),
            pattern=pattern,
        )

    @tool(
        description="Terminate a background shell task.",
        side_effect_level=SideEffectLevel.WRITE,
        requires_approval=True,
    )
    async def kill_shell(
        self,
        task_id: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        return await self.runtime.kill_shell(task_id)
