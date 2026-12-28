"""Durable delegation receipts and safeguards for resumed Fibre work."""

from __future__ import annotations

from sagents.v2.contracts.items import JsonBlock
from sagents.v2.contracts.run_state import RunState


async def delivery_write_barrier(
    store, run, worker_id, call, *, source_session_id=None
):
    """A delivery is a new Run, but permission to write is not permission to replay."""
    from sagents.v2.agent.autonomous_recovery import unresolved_effects
    from sagents.v2.contracts.events import ToolEventData

    from sagents.v2.agent.multi_agent.background import (
        BACKGROUND_INVOCATION,
        MAX_DELIVERY_ATTEMPTS,
        BackgroundTasks,
        task_lineage,
    )

    session_id = source_session_id or run.session_id
    chain = await task_lineage(store, worker_id, session_id)
    ids = dict.fromkeys([run.run_id])
    for worker, origin, _ in chain:
        state = (await store.get_run(worker)).state
        if state not in {RunState.COMPLETED, RunState.FAILED}:
            return "This task is no longer ready for follow-up. Respect cancellation or pending approval."
        ids[worker] = ids[origin] = None
        origin_run = await store.get_run(origin)
        for child in await store.managed_session_heads(origin):
            sibling = child.first
            if (
                sibling.run_id == worker
                or sibling.invocation_mode != BACKGROUND_INVOCATION
                or sibling.created_at < origin_run.created_at
            ):
                continue
            if (
                await store.get_start_command(sibling.run_id)
            ).background_of_run_id != origin:
                continue
            ids[sibling.run_id] = None
            # A previous sibling's delivery may already have performed the shared action.
            snapshot = await store.get_run(sibling.run_id)
            actor = await store.get_run_context(origin)
            for attempt in range(1, MAX_DELIVERY_ATTEMPTS + 1):
                prior_delivery = await store.find_start_run(
                    session_id, BackgroundTasks._delivery_key(snapshot, attempt), actor
                )
                if (
                    not prior_delivery
                    or prior_delivery[1].background_delivery_of != sibling.run_id
                ):
                    break
                ids[prior_delivery[0].run_id] = None
                if prior_delivery[0].state != RunState.FAILED:
                    break
    for prior in ids:
        events = await store.read_events(prior)
        if unresolved_effects(events):
            return "A prior operation has an unknown outcome. Verify it read-only and seek confirmation before writing."
        matching = set()
        for event in events:
            data = event.data
            if not isinstance(data, ToolEventData) or not data.operation_id:
                continue
            if (
                event.type == "tool.call.proposed"
                and data.tool_name == call.tool_name
                and data.arguments == call.arguments
            ):
                matching.add(data.operation_id)
            if (
                data.operation_id in matching
                and event.type in {"tool.call.succeeded", "tool.call.reconciled"}
                and data.error is None
            ):
                return "This exact operation already succeeded. Use the existing result; do not repeat it."
    return None


async def accepted_background_tasks(store, run_id, calls, results):
    """Scope the Judge to handoff only after verifying every submission receipt."""
    submitted = [c for c in calls if c.name == "sys_submit_background_tasks"]
    if not submitted:
        return ()
    by_call = {m.tool_call_id: m for m in results}
    ids = []
    for call in submitted:
        requested = call.arguments.get("tasks")
        result = by_call.get(call.tool_call_id)
        if not result or not isinstance(requested, list) or not requested:
            return ()
        block = next((b for b in result.content if isinstance(b, JsonBlock)), None)
        accepted = (
            block.value.get("tasks")
            if block and isinstance(block.value, dict)
            else None
        )
        if not isinstance(accepted, list) or len(accepted) != len(requested):
            return ()
        for entry in accepted:
            task_id = entry.get("task_id") if isinstance(entry, dict) else None
            if not isinstance(task_id, str) or not task_id or task_id in ids:
                return ()
            child = await store.get_start_command(task_id)
            if (
                child.background_of_run_id != run_id
                or child.config.metadata.get("parent_tool_call_id") != call.tool_call_id
            ):
                return ()
            ids.append(task_id)
    return tuple(ids)
