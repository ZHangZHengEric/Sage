"""Responses-only, request-local placement of the delegated session snapshot."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sagents.v2.agent.multi_agent import AgentMode, AgentRegistry
from sagents.v2.agent.multi_agent.context import AgentRosterContextProvider
from sagents.v2.context import (
    ContextSegment,
    ContextStability,
    DefaultContextAssembler,
    StaticContextProvider,
)
from sagents.v2.contracts.items import TextBlock
from sagents.v2.model.contracts import ModelMessage, ModelRequest, ModelToolCall
from sagents.v2.model.protocols import create_registered_model_provider
from sagents.v2.package.manifest.models import ModelRoute
from tests.sagents.v2.test_session_history_context_matrix import command


def model(protocol="openai-responses", **extra):
    return create_registered_model_provider(
        ModelRoute(provider=protocol, model="test", request={"extra": extra}),
        client=object(),
    )


async def request(state=None, *, with_tools=False):
    head = SimpleNamespace(
        first=SimpleNamespace(
            invocation_mode="delegation",
            admitted_agent_id="writer",
            session_id="child_1",
        ),
        latest=SimpleNamespace(
            state=SimpleNamespace(value=state), task_name="整理剧本"
        ),
    )
    roster = AgentRosterContextProvider(
        AgentRegistry(),
        AgentMode.TEAM,
        session_store=AsyncMock(
            managed_session_heads=AsyncMock(return_value=[head] if state else [])
        ),
    )
    skill = ContextSegment(
        segment_id="active_skill:script",
        stability=ContextStability.SEMI_STABLE,
        content="Skill example: <managed_sessions>example</managed_sessions>",
    )
    assembler = DefaultContextAssembler(
        system_instructions="Direct the film.",
        providers=(roster, StaticContextProvider((skill,))),
    )
    cmd = command("Keep <managed_sessions>user</managed_sessions>", "work")
    ledger = await assembler.initial_ledger(cmd)
    if with_tools:
        ledger = (
            *ledger,
            ModelMessage(
                role="assistant",
                tool_calls=(
                    ModelToolCall(tool_call_id="call_1", name="delegate", arguments={}),
                ),
            ),
            ModelMessage(
                role="tool", tool_call_id="call_1", content=(TextBlock(text="result"),)
            ),
        )
    messages = await assembler.prepare_messages(cmd, ledger, run_id="run")
    return ModelRequest(
        request_id="req", run_id="run", model_binding="primary", messages=messages
    )


@pytest.mark.asyncio
async def test_managed_sessions_remain_in_system_with_tool_results():
    payload = model().diagnostic_request(await request("running", with_tools=True))
    items = payload["input"]
    assert [i["type"] for i in items[-2:]] == ["function_call", "function_call_output"]
    assert all(i.get("role") != "developer" for i in items)
    assert "child_1" in str([item for item in items if item.get("role") == "system"])
    assert "<managed_sessions>user</managed_sessions>" in str(items)


@pytest.mark.asyncio
async def test_video_continuation_preserves_system_snapshot():
    from tests.sagents.v2.test_openai_responses_media import (
        META,
        VIDEO,
        FakeAsyncStream,
        fake_client,
        local_provider,
        terminal,
    )

    req = await request("completed")
    last = req.messages[-1]
    user = last.model_copy(update={"content": (*last.content, VIDEO)})
    req = req.model_copy(update={"messages": (*req.messages[:-1], user)})
    client = fake_client([])
    client.responses.create = AsyncMock(
        side_effect=[
            FakeAsyncStream([terminal(META)]),
            FakeAsyncStream([terminal()]),
        ]
    )
    provider = local_provider(client)
    _ = [event async for event in provider.stream(req)]
    first, second = [
        call.kwargs["input"] for call in client.responses.create.call_args_list
    ]
    system = [item for item in first if item.get("role") == "system"]
    assert "child_1" in str(system)
    assert [item for item in second if item.get("role") == "system"] == system
    assert second[-1]["type"] == "video_metadata_call_output"
