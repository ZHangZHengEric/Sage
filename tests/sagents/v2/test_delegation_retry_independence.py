"""Inline child recovery must progress while a sibling is still running."""

import asyncio

import pytest

from sagents.v2.contracts.commands import CancelRun, RunConfig
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.model_recovery import ModelRecoveryConfig
from tests.sagents.v2.test_builder_nested_teams import (
    CONTEXT, Models, delegate, open_app, package, run,
)


async def wait_until(check):
    async with asyncio.timeout(10):
        while not (value := await check()):
            await asyncio.sleep(0.02)
        return value


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["siblings", "nested-team"])
@pytest.mark.parametrize("outcome", ["recover", "exhaust", "cancel"])
async def test_child_model_retry_progresses_before_sibling_returns(tmp_path, nested, outcome):
    release_sibling = asyncio.Event()
    sibling_started = asyncio.Event()
    attempts = []

    def model_step(request):
        attempts.append(request.run_id)
        if outcome == "recover" and len(attempts) > 1:
            return None
        raise SageV2Error(RuntimeErrorInfo(
            code="model.transport_error",
            category=ErrorCategory.PROVIDER_TRANSIENT,
            message="controlled connection reset",
            retryable=True,
            safe_to_resume=True,
            metadata={"model_failure": {
                "kind": "transport", "phase": "transport",
                "retry_after_seconds": 30 if outcome == "cancel" else 0,
            }},
        ))

    async def before_stream(role, request):
        if role == "outsider":
            sibling_started.set()
            await release_sibling.wait()

    # Commit a tool result before the fault, so recovery also proves that
    # already-completed writes are not replayed.
    models = Models({
        "root": (delegate("director", "outsider") if nested else delegate("maker", "outsider"),),
        "director": (delegate("maker"),),
        ("director.maker" if nested else "maker"): (
            ("file_write", {"file_path": "result.txt", "content": "once"}), model_step,
        ),
    }, before_stream=before_stream)
    app, bindings, _ = await open_app(
        tmp_path, models,
        delegation={"max_concurrency": 8, "max_per_tenant": 6},
        scheduler={"plugin": "sage.scheduler.ephemeral", "config": {
            "max_concurrent_runs": 8, "max_concurrent_runs_per_tenant": 8,
        }},
    )
    task = None
    try:
        maker = await app.load_agent(package("maker"))
        outsider = await app.load_agent(package("outsider"))
        if nested:
            worker = await app.load_agent(package("director", ("maker",)), subagents={"maker": maker})
            children = {"director": worker, "outsider": outsider}
        else:
            children = {"maker": maker, "outsider": outsider}
        root = await app.load_agent(package("root", tuple(children)), subagents=children)
        task = asyncio.create_task(run(app, root, config=RunConfig(
            model_recovery=ModelRecoveryConfig(transient_retries=2, episode_seconds=60),
        )))
        await asyncio.wait_for(sibling_started.wait(), 10)

        async def scheduled_retry():
            if not attempts:
                return None
            events = await app.runtime.session_store.read_events(attempts[0])
            return next((event for event in events if event.type == "step.retry_scheduled"), None)

        await wait_until(scheduled_retry)
        if outcome == "cancel":
            child = await app.runtime.get_run(attempts[0])
            await app.runtime.cancel_run(CancelRun(
                run_id=child.run_id, expected_revision=child.revision,
                idempotency_key="cancel-during-child-retry", reason="user_cancelled",
            ), CONTEXT)

        async def child_finished():
            child = await app.runtime.get_run(attempts[0])
            return child if child.state.value in {"completed", "failed", "cancelled"} else None

        child = await wait_until(child_finished)
        assert child.state.value == {"recover": "completed", "exhaust": "failed", "cancel": "cancelled"}[outcome]
        assert len(attempts) == {"recover": 2, "exhaust": 3, "cancel": 1}[outcome]
        assert not release_sibling.is_set()
        assert not task.done(), "the parent must still await its unfinished sibling"
        child_events = await app.runtime.session_store.read_events(child.run_id)
        writes = [event for event in child_events if event.type == "tool.call.succeeded"
                  and event.data.tool_name == "file_write"]
        assert len(writes) == 1
        assert (tmp_path / "workspace/result.txt").read_text() == "once"
        release_sibling.set()
        parent, _ = await asyncio.wait_for(task, 10)
        assert parent.state.value == "completed"
    finally:
        release_sibling.set()
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await app.close()
        await bindings.close()


@pytest.mark.asyncio
async def test_child_stage_continuation_still_defers_to_parent(tmp_path):
    release_sibling = asyncio.Event()
    sibling_started = asyncio.Event()

    async def before_stream(role, request):
        if role == "outsider":
            sibling_started.set()
            await release_sibling.wait()

    models = Models({
        "root": (delegate("maker", "outsider"),),
        "maker": (("file_write", {"file_path": "result.txt", "content": "once"}),),
    }, before_stream=before_stream)
    app, bindings, _ = await open_app(tmp_path, models)
    task = None
    try:
        maker_package = package("maker")
        maker_definition = maker_package.agents["assistant"]
        maker_definition = maker_definition.model_copy(update={
            "budgets": maker_definition.budgets.model_copy(update={"max_steps": 1}),
        })
        maker = await app.load_agent(maker_package.model_copy(update={
            "agents": {"assistant": maker_definition},
        }))
        outsider = await app.load_agent(package("outsider"))
        children = {"maker": maker, "outsider": outsider}
        root = await app.load_agent(package("root", tuple(children)), subagents=children)
        task = asyncio.create_task(run(app, root, config=RunConfig(
            automatic_stage_continuation=True, max_stages=2,
        )))
        await asyncio.wait_for(sibling_started.wait(), 10)

        async def scheduled_stage():
            for role, request in models.seen:
                if role == "maker":
                    events = await app.runtime.session_store.read_events(request.run_id)
                    return next((event for event in events
                                 if event.type == "step.retry_scheduled"
                                 and event.data.state == "stage_scheduled"), None)
            return None

        await wait_until(scheduled_stage)
        assert sum(role == "maker" for role, _ in models.seen) == 1
        release_sibling.set()
        parent, _ = await asyncio.wait_for(task, 10)
        assert parent.state.value == "completed"
        parent_events = await app.runtime.session_store.read_events(parent.run_id)
        assert any(event.type == "step.retry_scheduled" and event.data.state == "delegation_wait"
                   for event in parent_events)
        assert sum(role == "maker" for role, _ in models.seen) == 2
    finally:
        release_sibling.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await app.close()
        await bindings.close()
