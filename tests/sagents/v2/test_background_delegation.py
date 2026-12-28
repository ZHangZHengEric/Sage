from __future__ import annotations

import asyncio
import shlex

import pytest

from sagents.v2.agent.multi_agent.background import BackgroundTasks
from sagents.v2.context.session_history import SessionHistoryLedgerBuilder
from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.items import JsonBlock, MessageItemData, TextBlock, Visibility
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.contracts.run_state import RunState
from sagents.v2.model import (
    ModelEventKind,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
)
from sagents.v2.package.manifest.runtime import RuntimeConfig
from sagents.v2.package.presets import BuiltinPackageFactory
from sagents.v2.testing.plugins.scripted_model import (
    ScriptedModelProvider,
    ScriptedModelStep,
)
from tests.sagents.v2.model_fixture import TEST_MODELS
from tests.sagents.v2.sdk_fixture import build_registered_app


_RAW_DELIVERY_CALL = (
    '<｜｜DSML｜｜ calls>\n'
    '<｜｜DSML｜｜ invoke name="sys_get_task_status">\n'
    '<｜｜DSML｜｜ parameter name="task_id" string="true">worker</｜｜DSML｜｜ parameter>\n'
    '</｜｜DSML｜｜ invoke>\n'
    '</｜｜DSML｜｜ calls>'
)


def response(text="", *calls):
    return ScriptedModelStep(
        events=(
            ModelStreamEvent(
                kind=ModelEventKind.COMPLETED,
                response=ModelResponse(
                    response_id="background-test",
                    text=text,
                    tool_calls=calls,
                    finish_reason="tool_calls" if calls else "stop",
                ),
            ),
        )
    )


def message(text):
    return InputItem(role="user", content=(TextBlock(text=text),))


async def until(check):
    async with asyncio.timeout(8):
        while True:
            result = await check()
            if result:
                return result
            await asyncio.sleep(0.025)


def background_runtime(
    tmp_path, *, continuation="sage.agent.continuation.deterministic"
):
    return RuntimeConfig.model_validate(
        {
            "capabilities": {
                "execution.binding": {
                    "plugin": "sage.execution.binding.local-workspace",
                    "config": {"workspace": str(tmp_path / "workspace")},
                },
                "tool.provider": {"plugin": "sage.tool.official"},
                "agent.tool-policy": {
                    "plugin": "sage.agent.tool-policy.default",
                    "config": {"approval_strategy": "auto_approve"},
                },
                "tool.selection-policy": {"plugin": "sage.tool-selection.direct"},
                "agent.continuation-policy": {"plugin": continuation},
            }
        }
    )


@pytest.mark.asyncio
async def test_spawned_background_worker_runs_python_with_default_grants(
    tmp_path, monkeypatch
):
    from sagents.v2.agent.policy.plugins.judge import LLMContinuationJudge
    from tests.sagents.v2.test_continuation_judge_matrix import _judge_step

    verdicts = ScriptedModelProvider((
        _judge_step("continue", reason="Check the computed file and give the answer."),
        _judge_step("completed"),
    ))
    phases = {}
    original_decide = LLMContinuationJudge.decide

    async def judge(self, context):
        if any(m.metadata.get("background_delivery_of") for m in context.ledger):
            self.model = verdicts
            return await original_decide(self, context)
        verdict = "delegated" if context.background_phase == "handoff" else "completed"
        model = ScriptedModelProvider((_judge_step(verdict),))
        result = await original_decide(LLMContinuationJudge(model), context)
        phases[context.background_phase] = model.requests[0]
        return result

    monkeypatch.setattr(LLMContinuationJudge, "decide", judge)
    package = BuiltinPackageFactory.create("assistant", package_id="test.spawn-python")
    root = package.entrypoint.agent
    definition = package.agents[root].model_copy(
        update={
            "mode": "fibre",
            "background_delegation": True,
            "tools": ("execute_shell_command",),
        }
    )
    package = package.model_copy(update={"agents": {root: definition}})
    # Keep the target ID predictable for the scripted second model turn.
    monkeypatch.setattr(
        "sagents.v2.tool.plugins.delegation.new_id", lambda prefix: "agent_coder"
    )
    router = ScriptedModelProvider(
        (
            response(
                "I’ll have a helper compute the product and then check the file.",
                ModelToolCall(
                    tool_call_id="spawn",
                    name="sys_spawn_agent",
                    arguments={
                        "name": "Coder",
                        "description": "Python",
                        "system_prompt": "Run Python.",
                    },
                ),
            ),
            response(
                "",
                ModelToolCall(
                    tool_call_id="submit",
                    name="sys_submit_background_tasks",
                    arguments={
                        "tasks": [
                            {
                                "agent_id": "agent_coder",
                                "task_name": "Compute",
                                "content": "Compute 6 * 7",
                            }
                        ]
                    },
                ),
            ),
            response("Submitted"),
            response("我再核实一下。"),
            response("", ModelToolCall(
                tool_call_id="verify", name="execute_shell_command",
                arguments={"command": shlex.join(["python3", "-I", "-S", "-c",
                    "from pathlib import Path; n=int(Path('answer.txt').read_text()); "
                    "assert n == 6*7; Path('verified.txt').write_text(str(n))"])},
            )),
            response("Verified: 42"),
        )
    )
    script = "from pathlib import Path; Path('answer.txt').write_text(str(6 * 7))"
    worker = ScriptedModelProvider(
        (
            response(
                "",
                ModelToolCall(
                    tool_call_id="python",
                    name="execute_shell_command",
                    arguments={
                        "command": shlex.join(["python3", "-I", "-S", "-c", script])
                    },
                ),
            ),
            response("Done"),
        )
    )
    app = await build_registered_app(
        tmp_path,
        models=TEST_MODELS,
        runtime=background_runtime(tmp_path, continuation="sage.agent.continuation.llm-judge"),
        model_factory=lambda context, _: (
            router if context.agent_id == package.metadata.id else worker
        ),
    )
    context = RequestContext(
        actor=ActorRef(
            principal_id="owner", tenant_id="tenant", principal_type=PrincipalType.USER
        )
    )
    try:
        loaded = await app.load_agent(package)
        parent = await app.entrypoint().run_stream(
            StartRun(
                agent_id=loaded.id,
                resolved_spec_hash=loaded.composition_hash,
                idempotency_key="spawn-python",
                input=(message("Run Python to verify 6 * 7"),),
            ),
            context,
            agent=loaded,
        )
        parent_result = await asyncio.wait_for(parent.wait(), timeout=5)
        assert parent_result.state == RunState.COMPLETED
        first = router.requests[0]
        assert first.reasoning_mode is None and first.tool_choice == "auto"
        assert {"execute_shell_command", "sys_spawn_agent", "sys_submit_background_tasks"} <= {
            tool.name for tool in first.tools
        }
        events = await app.runtime.session_store.read_events(parent.handle.run_id)
        replies = [e.data.item.data.content[0].text for e in events
                   if e.type == "message.completed" and e.data.display_in_conversation]
        assert replies == ["I’ll have a helper compute the product and then check the file.", "Submitted"]
        assert len(router.requests) == 3
        assert phases["handoff"].metadata["background_phase"] == "handoff"
        assert "foreground handoff" in str(phases["handoff"].messages[0])
        decision = [e.data for e in events if e.type == "continuation.decided"][-1]
        assert decision.reason_code == "judge.delegated"
        assert decision.details["completion_status"] == "delegated"
        assert "Compute 6 * 7" in phases["handoff"].messages[1].content[0].text.split("<verified_briefs>")[1]
        spawned = router.requests[1].messages[-1].content[0]
        assert isinstance(spawned, JsonBlock), spawned
        assert spawned.value["tools"] == ["execute_shell_command"]
        tasks = BackgroundTasks(app.runtime)
        (task,) = (await tasks.page((parent.handle.session_id,), context))["items"]

        async def finished():
            detail = await tasks.detail(task["task_id"], context)
            return detail if detail["state"] in {"completed", "failed"} else None

        assert (await until(finished))["state"] == "completed"
        assert {tool.name for tool in worker.requests[0].tools} == {
            "execute_shell_command",
            "sys_report_background_progress",
        }
        shell_result = worker.requests[-1].messages[-1].content[0]
        assert isinstance(shell_result, JsonBlock), shell_result
        assert shell_result.value["exit_code"] == 0, shell_result.value
        assert (tmp_path / "workspace" / "answer.txt").read_text() == "42"

        async def delivered():
            await tasks.settle_deliveries(
                app.service("execution.dispatcher")._recovery_agent.submit_background_delivery
            )
            detail = await tasks.detail(task["task_id"], context)
            return detail if detail["delivery_finished"] else None

        completed = await until(delivered)
        assert completed["delivery_succeeded"], completed
        assert (tmp_path / "workspace" / "verified.txt").read_text() == "42"
        assert [m["text"] for m in completed["delivery_messages"]] == ["Verified: 42"]
        assert phases["worker"].metadata["background_phase"] == "worker"
        assert len(verdicts.requests) == 2
        assert all(r.reasoning_mode is None for r in verdicts.requests)
        assert all(r.metadata["background_phase"] == "delivery" for r in verdicts.requests)
        assert "我再核实一下" in str(verdicts.requests[0].messages)
        assert "execute_shell_command" in str(verdicts.requests[1].messages)
        assert completed["delivery_attempt"] == 1
    finally:
        await app.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "restart_at, protocol_only",
    [
        (None, False),
        ("before_enqueue", False),
        ("while_running", False),
        ("before_delivery", False),
        (None, True),
    ],
)
async def test_fibre_background_runs_leave_chat_free_and_deliver_once(
    tmp_path, restart_at, protocol_only, monkeypatch
):
    from sagents.v2.agent.policy.plugins.continuation import CompositeContinuationPolicy
    from sagents.v2.agent.policy.plugins.judge import LLMContinuationJudge, LLMJudgeContinuationPolicy
    from tests.sagents.v2.test_continuation_judge_matrix import _judge_step

    async def judge(self, context):
        if context.background_phase == "handoff" and not context.response.tool_calls:
            return await LLMContinuationJudge(
                ScriptedModelProvider((_judge_step("delegated"),))
            ).decide(context)
        if any(m.metadata.get("background_delivery_of") for m in context.ledger):
            assert context.ledger[0].metadata.get("background_delivery_of")
            assert "17 加 26" not in str(context.ledger)
            assert "Delegate two tasks" in str(context.ledger)
        return await CompositeContinuationPolicy().decide(context)

    monkeypatch.setattr(LLMJudgeContinuationPolicy, "decide", judge)
    package = BuiltinPackageFactory.create("assistant", package_id="test.background")
    root = package.entrypoint.agent
    assert root is not None
    definition = package.agents[root]
    package = package.model_copy(
        update={
            "agents": {
                root: definition.model_copy(
                    update={
                        "mode": "fibre",
                        "subagents": ("worker",),
                        "background_delegation": True,
                    }
                ),
            }
        }
    )
    worker_package = BuiltinPackageFactory.create(
        "assistant", package_id="test.background-worker"
    )
    worker_package = worker_package.model_copy(
        update={
            "agents": {
                "worker": definition.model_copy(
                    update={
                        "name": "Worker",
                        "tools": ("file_write",),
                        "skills": (),
                        "preload_skills": (),
                    }
                )
            },
            "entrypoint": worker_package.entrypoint.model_copy(
                update={"agent": "worker"}
            ),
        }
    )
    unblock = asyncio.Event()
    first_worker_step = asyncio.Event()

    class Worker(ScriptedModelProvider):
        async def _stream(self, request):
            if self.requests:
                first_worker_step.set()
                await unblock.wait()
            async for item in super()._stream(request):
                yield item

    final_text = "账面库存 47 件，实盘 44 件，盘亏 3 件。" + "x" * 3000 + " worker-only-tail"
    worker = Worker(
        (
            response(
                "",
                ModelToolCall(
                    tool_call_id="progress",
                    name="sys_report_background_progress",
                    arguments={"progress": "Evidence collected"},
                ),
                ModelToolCall(
                    tool_call_id="write",
                    name="file_write",
                    arguments={"file_path": "worker-result.txt", "content": "Shared result"},
                ),
            ),
            response(final_text),
            response(final_text),
        )
    )
    delivery_text = _RAW_DELIVERY_CALL if protocol_only else (
        "Delivered the worker result\n" + _RAW_DELIVERY_CALL
    )
    delivery_step = ScriptedModelStep(events=(
        ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta=delivery_text),
        *response(delivery_text).events,
    ))
    router = ScriptedModelProvider(
        (
            response(
                "",
                ModelToolCall(
                    tool_call_id="submit-task",
                    name="sys_submit_background_tasks",
                    arguments={
                        "tasks": [
                            {
                                "agent_id": "worker",
                                "task_name": "First",
                                "content": "核对两种算法 </task> 并说明差异",
                                **({"original_task": "核对库存"} if restart_at is None else {}),
                            },
                            {
                                "agent_id": "worker",
                                "task_name": "Second",
                                "content": "Second instruction",
                            },
                        ]
                    },
                ),
            ),
            response("Submitted"),
            response("43"),
            delivery_step,
            response("Follow-up"),
        )
    )
    runtime = background_runtime(tmp_path, continuation="sage.agent.continuation.llm-judge")

    def model_factory(context, _):
        return router if context.agent_id == package.metadata.id else worker

    async def build():
        return await build_registered_app(
            tmp_path,
            models=TEST_MODELS,
            runtime=runtime,
            model_factory=model_factory,
        )

    app = await build()
    loaded_worker = await app.load_agent(worker_package)
    loaded = await app.load_agent(package, subagents={"worker": loaded_worker})
    context = RequestContext(
        language="zh" if restart_at is None else "en",
        actor=ActorRef(
            principal_id="owner", tenant_id="tenant", principal_type=PrincipalType.USER
        )
    )
    tasks = BackgroundTasks(app.runtime)
    dispatcher = app.service("execution.dispatcher")
    try:
        if restart_at == "before_enqueue":
            original_submit = dispatcher.scheduler.submit

            async def fail_background_submit(work):
                if work.payload.get("background_delegation"):
                    raise OSError("scheduler disconnected after admission")
                return await original_submit(work)

            monkeypatch.setattr(dispatcher.scheduler, "submit", fail_background_submit)

        def start(key, text, session_id=None):
            return StartRun(
                session_id=session_id,
                agent_id=loaded.id,
                resolved_spec_hash=loaded.composition_hash,
                idempotency_key=key,
                input=(message(text),),
            )

        parent = await app.entrypoint().run_stream(
            start("parent", "Delegate two tasks"), context, agent=loaded
        )
        parent_result = await asyncio.wait_for(parent.wait(), timeout=5)
        assert parent_result.state == RunState.COMPLETED
        events = await app.runtime.session_store.read_events(parent.handle.run_id)
        assert [e.data for e in events if e.type == "continuation.decided"][-1].reason_code == "judge.delegated"
        page = await tasks.page((parent.handle.session_id,), context)
        assert {item["title"] for item in page["items"]} == {"First", "Second"}
        if restart_at == "before_enqueue":
            assert {item["state"] for item in page["items"]} == {"queued"}
            await app.close()
            app = await build()
            tasks = BackgroundTasks(app.runtime)
            dispatcher = app.service("execution.dispatcher")
            loaded = await app.agent_for_run(parent.handle.run_id, context)
        await asyncio.wait_for(first_worker_step.wait(), timeout=5)
        first, second = sorted(page["items"], key=lambda item: item["title"])
        running = await tasks.detail(first["task_id"], context)
        assert running["state"] == "running"
        assert running["summary"] == "Evidence collected", (
            [tool.name for tool in worker.requests[0].tools],
            [
                (event.type, event.data.error, event.data.execution_result)
                for event in await app.runtime.session_store.read_events(
                    first["task_id"]
                )
                if event.type.startswith("tool.")
            ],
        )
        assert (await tasks.detail(second["task_id"], context))["state"] == "queued"
        assert (
            await tasks.steer(
                first["task_id"], "Additional details", "steer-one", context
            )
        )["accepted"]
        assert (await tasks.stop(second["task_id"], "stop-one", context))[
            "state"
        ] == "cancelled"

        question = "17 加 26 等于多少？" + ("" if restart_at else "只回复数字。")
        if restart_at == "before_delivery":
            question = "库存回来后先说盘亏数量。另一个问题，" + question
        next_turn = await app.entrypoint().run_stream(
            start("next-turn", question, parent.handle.session_id),
            context,
            agent=loaded,
        )
        assert (
            await asyncio.wait_for(next_turn.wait(), timeout=5)
        ).state == RunState.COMPLETED
        if restart_at == "while_running":
            first_worker_step.clear()
            await asyncio.wait_for(app.close(), timeout=5)
            app = await build()
            tasks = BackgroundTasks(app.runtime)
            dispatcher = app.service("execution.dispatcher")
            await asyncio.wait_for(first_worker_step.wait(), timeout=5)
        unblock.set()

        async def worker_completed():
            task = await tasks.detail(first["task_id"], context)
            return task if task["state"] == "completed" else None

        result = await until(worker_completed)
        assert result["summary"] == final_text[:1200]
        assert "Additional details" in str(worker.requests[-1].messages)
        assert any(
            event.type == "steer.applied"
            for event in await app.runtime.session_store.read_events(first["task_id"])
        )
        full = await tasks.detail(first["task_id"], context, include_result=True)
        assert full["result_text"] == final_text
        assert (tmp_path / "workspace" / "worker-result.txt").read_text() == "Shared result"
        if restart_at == "before_delivery":
            await app.close()
            app = await build()
            tasks = BackgroundTasks(app.runtime)
            dispatcher = app.service("execution.dispatcher")
            assert (await tasks.detail(first["task_id"], context))[
                "summary"
            ] == final_text[:1200]

        async def deliver():
            await tasks.settle_deliveries(
                dispatcher._recovery_agent.submit_background_delivery
            )
            run_list = await app.runtime.session_store.list_session_runs(
                parent.handle.session_id
            )
            deliveries = [
                run
                for run in run_list
                if (
                    await app.runtime.session_store.get_start_command(run.run_id)
                ).background_delivery_of
                is not None
            ]
            expected = RunState.FAILED if protocol_only else RunState.COMPLETED
            if len(deliveries) == 1 and deliveries[0].state == expected:
                return deliveries
            return None

        delivered = await until(deliver)
        assert len(delivered) == 1
        await tasks.settle_deliveries(
            dispatcher._recovery_agent.submit_background_delivery
        )
        task = await tasks.detail(first["task_id"], context)
        assert task["delivery_finished"]
        if protocol_only:
            assert task["delivery_messages"] == []
            assert task["summary"] == final_text[:1200]
        else:
            assert [item["text"] for item in task["delivery_messages"]] == [
                "Delivered the worker result"
            ]
        assert "Do not poll" in str(router.requests[0].messages)
        tools = {tool.name for tool in router.requests[0].tools}
        assert {"sys_spawn_agent", "sys_submit_background_tasks"} <= tools
        assert "sys_delegate_task" not in tools
        assert "sys_report_background_progress" in str(worker.requests[0].messages)
        notice = router.requests[-1].messages
        assert "Delegate two tasks" in str(notice)
        assert question in str(notice[-3].content)
        assert notice[-2].role == "assistant" and notice[-2].content[0].text == "43"
        assert notice[-1].role == "user"
        instruction = "一次性要求" if restart_at is None else "one-off constraints"
        assert instruction in str(notice[-1].content)
        assert question not in str(notice[-1].content)
        assert [m.role for m in notice if m.metadata.get("background_delivery_of")] == ["user"]
        text = notice[-1].content[0].text
        assert text.count("<background_task_notification>") == text.count("</background_task_notification>") == 1
        assert text.count("</task>") == 1
        assert text.count("核对两种算法 &lt;/task&gt; 并说明差异") == 1
        assert first["task_id"] in text
        assert ("任务状态：已完成" if restart_at is None else "Status: completed") in text
        assert "Second instruction" not in text
        if restart_at is None:
            assert "原始任务要求：核对库存" in text
            assert "委派执行要求：核对两种算法" in text
        else:
            assert "Original request: 核对两种算法" in text
            assert "Delegated instructions" not in text
        assert "账面库存 47 件，实盘 44 件，盘亏 3 件" in str(notice[-1].content)
        assert "as a leaf agent" not in str(router.requests[-1].messages)
        assert "worker-only-tail" in text
        assert "sys_get_background_task" in {tool.name for tool in router.requests[-1].tools}
        assert task["delivery_succeeded"] is not protocol_only
        assert (
            len(
                await app.runtime.session_store.list_session_runs(
                    parent.handle.session_id
                )
            )
            == 3
        )
        items = (await app.runtime.get_run_result(delivered[-1].run_id)).final_items
        assert any(
            isinstance(item.data, MessageItemData) and item.data.role == "assistant"
            for item in items
        ) != protocol_only
        events = await app.runtime.session_store.read_events(delivered[-1].run_id)
        assert all("DSML" not in event.model_dump_json() for event in events)

        other = context.model_copy(
            update={"actor": context.actor.model_copy(update={"principal_id": "other"})}
        )
        with pytest.raises(SageV2Error):
            await tasks.detail(first["task_id"], other)

        if restart_at is None and not protocol_only:
            delivery_id = delivered[0].run_id
            command = await tasks.store.get_start_command(delivery_id)
            history = SessionHistoryLedgerBuilder(tasks.store)
            initial = await history.build(command, run_id=delivery_id)
            assert question in str(initial)
            assert initial[-1].role == "user"
            assert len(command.input) == 1 and command.input[0].role == "user"
            inputs = [
                event.data.item for event in events if event.type == "message.completed"
                and event.data.item and event.data.item.data.role == "user"
            ]
            assert len(inputs) == 1 and inputs[0].visibility == Visibility.MODEL_VISIBLE
            rebuild = await history.prepare_rebuild(delivery_id)
            replay = await rebuild(command, run_id=delivery_id)
            assert replay == await history.rebuild(command, run_id=delivery_id)
            assert replay[:-1] == initial
            assert replay[-1].role == "assistant"

            follow_up = await app.entrypoint().run_stream(
                start("follow-up", "What was the discrepancy?", parent.handle.session_id),
                context,
                agent=loaded,
            )
            assert (await asyncio.wait_for(follow_up.wait(), timeout=5)).state == RunState.COMPLETED
            chat = str(router.requests[-1].messages)
            assert question in chat
            assert "Delivered the worker result" in chat
            assert instruction not in chat
            assert "background_delivery_of" not in chat

            find_start_run = tasks.access.find_start_run
            get_run_result = tasks.store.get_run_result

            async def failed_delivery(*args, **kwargs):
                found = await find_start_run(*args, **kwargs)
                if found is None:
                    return None
                run, command = found
                return run.model_copy(update={"state": RunState.FAILED}), command

            async def failed_result(run_id):
                result = await get_run_result(run_id)
                if run_id != delivery_id:
                    return result
                return result.model_copy(update={
                    "outcome": RunState.FAILED,
                    "error": RuntimeErrorInfo(
                        code="judge.plain_text_no_progress",
                        category=ErrorCategory.VALIDATION,
                        message="Legacy judge rejected the notice.",
                    ),
                })

            monkeypatch.setattr(tasks.access, "find_start_run", failed_delivery)
            monkeypatch.setattr(tasks.store, "get_run_result", failed_result)
            recovered = await tasks.detail(first["task_id"], context)
            assert recovered["delivery_messages"] == []
            assert recovered["delivery_state"] == "failed"

            async def malformed_result(run_id):
                result = await failed_result(run_id)
                if run_id != delivery_id:
                    return result
                return result.model_copy(update={
                    "final_items": tuple(
                        item.model_copy(update={
                            "data": item.data.model_copy(update={
                                "content": (TextBlock(text=_RAW_DELIVERY_CALL),),
                            }),
                        })
                        if isinstance(item.data, MessageItemData) and item.data.role == "assistant"
                        else item
                        for item in result.final_items
                    ),
                })

            monkeypatch.setattr(tasks.store, "get_run_result", malformed_result)
            repaired = await tasks.detail(first["task_id"], context)
            assert repaired["delivery_messages"] == []
            assert task["delivery_messages"][0]["id"] in repaired["hidden_delivery_message_ids"]

            monkeypatch.setattr(tasks.access, "find_start_run", find_start_run)
            monkeypatch.setattr(tasks.store, "get_run_result", get_run_result)
            worker_command = await tasks.store.get_start_command(first["task_id"])
            shared = worker_command.model_copy(update={"idempotency_key": "old-private-submission"})
            private = shared.model_copy(update={
                "config": shared.config.model_copy(update={
                    "metadata": {**shared.config.metadata, "workspace_policy": "private_child"},
                }),
            })
            legacy = await app.runtime.start_run(private, context)
            with pytest.raises(SageV2Error) as conflict:
                await app.runtime.start_run(shared, context)
            assert conflict.value.info.code == "idempotency.conflict"
            existing = await tasks.find_legacy_submission(shared, context)
            assert existing.run_id == legacy.run_id
    finally:
        unblock.set()
        await app.close()


@pytest.mark.asyncio
async def test_background_approval_is_projected_from_and_resumes_the_worker():
    from sagents.v2.contracts.commands import CommandDecision
    from tests.sagents.v2.test_ephemeral_session_store_matrix import (
        CONTEXT,
        reply_command,
        running_runtime,
        start_command,
        suspension_records,
    )

    runtime, source_session_id, source_run_id = await running_runtime()
    command = start_command("background-approval").model_copy(
        update={
            "background_of_run_id": source_run_id,
            "invocation_mode": "background_delegation",
            "config": start_command("background-approval").config.model_copy(
                update={
                    "metadata": {"task_name": "Needs approval"},
                }
            ),
        }
    )
    worker = await runtime.start_run(command, CONTEXT)
    running = await runtime.start_execution(
        run_id=worker.run_id,
        expected_revision=worker.run_revision,
        context=CONTEXT,
        idempotency_key="execute-background-approval",
    )
    checkpoint, request, suspension = suspension_records(
        worker.session_id, worker.run_id
    )
    await runtime.commit_suspension(
        run_id=worker.run_id,
        expected_revision=running.revision,
        checkpoint=checkpoint,
        suspension=suspension,
        interaction=request,
        context=CONTEXT,
        idempotency_key="suspend-background",
    )
    tasks = BackgroundTasks(runtime)
    task = await tasks.detail(
        worker.run_id, CONTEXT, source_session_id=source_session_id
    )
    assert task["state"] == "waiting_for_user"
    assert task["interaction"]["run_id"] == worker.run_id
    revision = task["interaction_expected"]
    run = await runtime.get_run(worker.run_id)
    old_reply = reply_command(run, request, suspension, "stale-reply").model_copy(
        update={
            "expected_revision": revision["revision"] - 1,
        }
    )
    assert (
        await runtime.reply_interaction(old_reply, CONTEXT)
    ).decision == CommandDecision.REJECTED
    accepted = reply_command(
        run, request, suspension, "background-approval-reply"
    ).model_copy(
        update={
            "expected_suspension_revision": revision["suspension_revision"],
            "expected_interaction_revision": revision["interaction_revision"],
        }
    )
    assert (
        await runtime.reply_interaction(accepted, CONTEXT)
    ).decision == CommandDecision.ACCEPTED
    assert (await runtime.get_run(worker.run_id)).state == RunState.RESUMING
    assert (await runtime.get_run(source_run_id)).state == RunState.RUNNING


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, opening, ending", [
    ("比较两种共读方式的利弊", "我会从互动和理解两个方面比较。", "第一种方式更重视互动。"),
    ("六乘七是多少？", "42", ""),
    ("设计完整的七天亲子阅读方案", "我先按你说的睡前十分钟来安排。", "第一天先一起看封面。"),
    ("请推导并证明这个不等式对所有自然数成立", "这个不等式的具体表达式是什么？", ""),
    ("Run Python to verify the result", "Which result do you want me to check?", ""),
])
async def test_text_only_fibre_streams_first_reply_before_completion(
    tmp_path, prompt, opening, ending
):
    from sagents.v2.contracts.commands import RunConfig
    from sagents.v2.prompt_i18n import prompt_text
    from sagents.v2.model import OpenAICompatibleModelProvider
    from tests.sagents.v2.test_openai_compatible_model_matrix import (
        FakeClient,
        FakeCompletions,
        FakeStream,
        chunk,
        config,
    )

    release = asyncio.Event()

    class PausedStream(FakeStream):
        async def _iterate(self):
            yield chunk(content=opening)
            await release.wait()
            yield chunk(content=ending, finish="stop")

    calls = FakeCompletions(stream=PausedStream([]))
    model = OpenAICompatibleModelProvider(config(), client=FakeClient(calls))
    package = BuiltinPackageFactory.create("assistant", package_id="test.text-fibre")
    root = package.entrypoint.agent
    definition = package.agents[root].model_copy(
        update={
            "mode": "fibre",
            "background_delegation": True,
            "instructions": package.agents[root].instructions.model_copy(
                update={"inline": "按用户的需求回答。"}
            ),
            "tools": (),
        }
    )
    package = package.model_copy(update={"agents": {root: definition}})
    app = await build_registered_app(
        tmp_path,
        models=TEST_MODELS,
        runtime=background_runtime(tmp_path),
        model_factory=lambda *_: model,
    )
    try:
        loaded = await app.load_agent(package)
        run = await app.entrypoint().run_stream(
            StartRun(
                agent_id=loaded.id,
                resolved_spec_hash=loaded.composition_hash,
                idempotency_key="text-only",
                input=(message(prompt),),
                config=RunConfig(metadata={"response_language": "zh"}),
            ),
            RequestContext(
                actor=ActorRef(
                    principal_id="owner",
                    tenant_id="tenant",
                    principal_type=PrincipalType.USER,
                )
            ),
            agent=loaded,
        )

        visible, replies = [], []
        async with asyncio.timeout(5):
            async for event in run.events:
                if event.type == "message.completed" and event.data.display_in_conversation:
                    replies.append(event.data.item.data.content[0].text)
                if event.type == "message.delta" and event.data.display_in_conversation:
                    visible.append(event.data.delta)
                    release.set()
        assert visible[0] == opening
        assert replies == [opening + ending]
        assert (await asyncio.wait_for(run.wait(), timeout=5)).state == RunState.COMPLETED
        (sent,) = calls.calls
        system = "\n".join(str(m["content"]) for m in sent["messages"] if m["role"] == "system")
        assert sent["tool_choice"] == "auto"
        assert "sys_get_background_task" in {tool["function"]["name"] for tool in sent["tools"]}
        assert system.count(prompt_text("fibre_first_reply", "zh")) == 1
        assert "按用户的需求回答。" in system
        assert "能直接回答就直接回答" not in system
    finally:
        release.set()
        await app.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["simple", "team", "fibre"])
async def test_chat_without_background_receipts_has_only_four_judge_verdicts(tmp_path, mode):
    package = BuiltinPackageFactory.create("assistant", package_id="test.judge-mode")
    root = package.entrypoint.agent
    agent = package.agents[root].model_copy(update={
        "mode": mode, "background_delegation": mode == "fibre", "tools": (),
    })
    package = package.model_copy(update={"agents": {root: agent}})
    model = ScriptedModelProvider((
        response("Hello!"),
        response('{"decision":"completed","reason":"Answered the greeting."}'),
    ))
    app = await build_registered_app(
        tmp_path, models=TEST_MODELS,
        runtime=background_runtime(tmp_path, continuation="sage.agent.continuation.llm-judge"),
        model_factory=lambda *_: model,
    )
    try:
        loaded = await app.load_agent(package)
        run = await app.entrypoint().run_stream(
            StartRun(agent_id=loaded.id, resolved_spec_hash=loaded.composition_hash,
                     idempotency_key="chat", input=(message("Hi"),)),
            RequestContext(actor=ActorRef(
                principal_id="owner", tenant_id="tenant", principal_type=PrincipalType.USER,
            )),
            agent=loaded,
        )
        assert (await asyncio.wait_for(run.wait(), timeout=5)).state == RunState.COMPLETED
        _, judge = model.requests
        assert judge.metadata["purpose"] == "continuation_judge"
        system = judge.messages[0].content[0].text
        assert "continue|completed|need_user_input|blocked" in system
        assert "delegated" not in system
    finally:
        await app.close()
