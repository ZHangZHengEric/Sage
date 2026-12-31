"""Count Judge message text tokens locally with tiktoken, without provider calls.

Run from each checkout with PYTHONPATH=. and the same version of this script.
These deterministic fixtures measure input only, excluding wire format, caching
and provider-specific chat wrappers.
"""

import asyncio
import json

import tiktoken

from sagents.v2.agent.policy import ContinuationContext, LLMContinuationJudge
from sagents.v2.contracts.items import JsonBlock, TextBlock
from sagents.v2.model import (
    ModelEventKind,
    ModelMessage,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
)


class Capture:
    async def stream(self, request):
        self.messages = request.messages
        decision = (
            "delegated"
            if request.metadata.get("background_phase") == "handoff"
            else "completed"
        )
        yield ModelStreamEvent(
            kind=ModelEventKind.COMPLETED,
            response=ModelResponse(
                response_id="fixture",
                finish_reason="stop",
                text=json.dumps({"decision": decision, "reason": "benchmark"}),
            ),
        )


def message(role, text):
    return ModelMessage(role=role, content=(TextBlock(text=text),))


def context(count=0, *, history=0, skill=False, phase=None):
    handoff = phase == "handoff"
    messages = []
    for i in range(history):
        messages.extend(
            [
                message("user", f"第{i}期的预算是多少？"),
                message("assistant", f"第{i}期的预算为{1000 + i}元。"),
            ]
        )
    question = "你好" if not count and not handoff else "请核对全部文件的检查结果。"
    reply = "你好！" if question == "你好" else "全部文件均已通过检查。"
    if phase == "delivery":
        question += "助手已完成核查，请复核后交付。"
    messages.append(message("user", question))
    for i in range(count):
        call = ModelToolCall(
            tool_call_id=f"c{i}",
            name="verify_file",
            arguments={"file_path": f"item-{i}.csv"},
        )
        output = {
            "passed": True,
            "size_bytes": 4096 + i,
            "log": "".join(
                f"Row {j}: validated amount {100 * i + j}, no warnings.\n"
                for j in range(20)
            ),
        }
        messages.extend(
            [
                ModelMessage(role="assistant", tool_calls=(call,)),
                ModelMessage(
                    role="tool",
                    tool_call_id=call.tool_call_id,
                    metadata={"runtime_tool_status": "completed"},
                    content=(JsonBlock(value=output),),
                ),
            ]
        )
    if handoff:
        reply = "我已交给助手核对，稍后会把检查结果发给你。"
        call = ModelToolCall(
            tool_call_id="submit",
            name="sys_submit_background_tasks",
            arguments={"tasks": [{"agent_id": "a", "content": question}]},
        )
        messages.extend(
            [
                ModelMessage(role="assistant", tool_calls=(call,)),
                ModelMessage(
                    role="tool",
                    tool_call_id="submit",
                    metadata={"runtime_tool_status": "completed"},
                    content=(JsonBlock(value={"tasks": [{"task_id": "task1"}]}),),
                ),
            ]
        )
    messages.append(message("assistant", reply))
    segments = [("agent_instructions", "你是项目助手，请按用户要求回复。")]
    if skill:
        segments.append(
            (
                "active_skill:report",
                "<skill_content>## 工作步骤\n"
                + "".join(
                    f"步骤 {i}：读取第{i}份表格，检查数据并记录结果。\n"
                    for i in range(100)
                )
                + "## 验收\n确认每份表格都通过检查。</skill_content>",
            )
        )
    extra = {}
    if "system_layout" in ContinuationContext.model_fields:
        extra["system_layout"] = tuple((key, len(body)) for key, body in segments)
    return ContinuationContext(
        run_id="sample",
        step_number=1,
        max_steps=100,
        language="zh",
        ledger=tuple(messages),
        response=ModelResponse(response_id="reply", text=reply, finish_reason="stop"),
        agent_system_requirements="\n".join(body for _, body in segments),
        available_tools=("verify_file", "sys_submit_background_tasks"),
        background_phase=phase,
        background_task_ids=("task1",) if handoff else (),
        **extra,
    )


async def main():
    encoding = tiktoken.get_encoding("o200k_base")
    cases = {
        "chat": {},
        "history_20": {"history": 20},
        "handoff": {"phase": "handoff"},
        "worker": {"phase": "worker", "count": 10},
        "delivery": {"phase": "delivery", "count": 1},
        "one": {"count": 1},
        "ten": {"count": 10},
        "fifty": {"count": 50},
        "skill_ten": {"count": 10, "skill": True},
    }
    for case, options in cases.items():
        provider = Capture()
        await LLMContinuationJudge(provider).decide(context(**options))
        sizes = [
            len(encoding.encode_ordinary(m.content[0].text)) for m in provider.messages
        ]
        print(case, *sizes, sum(sizes))


if __name__ == "__main__":
    asyncio.run(main())
