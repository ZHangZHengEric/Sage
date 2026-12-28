"""Low-latency foreground routing and safeguards for resumed Fibre work."""

from __future__ import annotations

import re

from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.run_state import RunState
from sagents.v2.prompt_i18n import run_prompt_language

# Prefer precision: leave ambiguous prompts, status questions and explicit
# formatting constraints to the model. Never quote untrusted input in a receipt.
_DIRECT = re.compile(
    r"(?:不要|别|无需|不用|禁止|不许|不需要|不允许|不能|不准).{0,12}(?:后台|委派|工具|回复|助[手理])"
    r"|(?:方案|计划|调研|证明)(?:是什么|是什么意思|怎么写|有用吗)|请解释|这句话|你能否|无需执行|暂不执行|只(?:要|需|返回|输出|回复|给)|直接(?:回答|给出|输出)|自己完成|先问|进度|取消|停止|不委派|不交办|不使用|不要执行|先确认|先别|翻译|改写这句|发送邮件|转账|支付"
    r"|\b(?:only|without|do not|don't|no tools|no delegation|translate|never delegate|cancel|stop|status|yourself|ask me first)\b",
    re.I,
)
_ROUTES = (
    (
        r"(?:运行|执行|编写|实测|验证|核验|run|execute|verify).{0,24}(?:python|代码|算法|code)"
        r"|(?:python|代码|算法|code).{0,24}(?:运行|执行|测试|验证|核验|test|verify)",
        "我先梳理输入和预期结果，再用实际运行的数据核验。",
        "I’ll check the inputs and verify the result by running the code.",
    ),
    (
        r"(?:证明|推导|\bprove\b|\bderive\b).{5,}|(?:数学|定理|算法|命题|不等式).{0,24}(?:证明|推导|推理)",
        "我先拆开已知条件和待证结论，再逐步检查推导。",
        "I’ll separate the assumptions from the claim and check each inference.",
    ),
    (
        r"(?:设计|制定|规划|整理|写|做|拟|给|生成|完整|[一二三四五六七八九十百两0-9]{1,3}(?:天|周|个月)).{0,48}(?:方案|计划|策划案|课程表)"
        r"|(?:design|create|draft|write|develop).{0,60}\b(?:plan|proposal|curriculum)\b",
        "我先理清目标和时间安排，再把方案拆成可执行的步骤。",
        "I’ll map out the goals and timing, then turn them into actionable steps.",
    ),
    (
        r"(?:调研|多来源|交叉核实|综合分析|深入分析|对比分析|多步分析|长文撰写|(?:完成|做|撰写|写|出具).{0,36}(?:数据分析|研究报告|长文))"
        r"|\b(?:research report|in-depth analysis|cross-check|multiple sources|long-form)\b",
        "我先列出需要核实的关键问题，再逐项整理依据和结论。",
        "I’ll identify the key questions and check the evidence for each conclusion.",
    ),
    (
        r"(?:请|帮|交给|安排).{0,16}(?:后台执行|后台助手|后台处理|委派给后台)|\b(?:delegate|run in the background)\b",
        "我先整理执行要求和验收标准，完成后在这里交付结果。",
        "I’ll outline the work and acceptance criteria, then report the result here.",
    ),
)


def opening_for(command):
    if (
        command.parent_run_id
        or command.background_of_run_id
        or command.background_delivery_of
        or command.invocation_mode not in (None, "normal")
        or command.continuation_of_run_id
    ):
        return None
    text = "\n".join(
        block.text
        for item in command.input
        if item.role == "user"
        for block in item.content
        if isinstance(block, TextBlock)
    ).strip()
    if (
        not text
        or _DIRECT.search(text)
        or re.search(
            r"^(?:什么是|如何|怎么|能否|可以吗|解释一下|what is|how (?:do|to)|can you explain)",
            text,
            re.I,
        )
    ):
        return None
    for pattern, zh, en in _ROUTES:
        if re.search(pattern, text, re.I):
            if run_prompt_language(command.config.metadata) != "zh":
                return en
            duration = re.search(
                r"[一二三四五六七八九十百两0-9]{1,3}(?:天|周|个月)", text
            )
            if duration and "方案" in zh:
                return f"我先梳理目标，再把这{duration.group()}的安排拆成可以逐步执行的计划。"
            return zh
    return None


def routing_request(request):
    """Use the existing first call for assignment, never an acknowledgement call."""
    tools = tuple(
        t
        for t in request.tools
        if t.name in {"sys_spawn_agent", "sys_submit_background_tasks"}
    )
    if (
        request.tool_choice == "none"
        or request.response_format
        or request.response_schema
        or {t.name for t in tools} != {"sys_spawn_agent", "sys_submit_background_tasks"}
    ):
        return request
    return request.model_copy(
        update={"tools": tools, "tool_choice": "required", "reasoning_mode": "minimum"}
    )


def progress_only(text):
    """Reject short promises even when a text-only fallback policy accepts them."""
    if re.search(r"已核实|已验证|核实后发现|结果(?:为|是)|确认如下|[：:]|\d", text):
        return False
    return bool(
        re.fullmatch(
            r"(?:(?:后台)?(?:任务|结果)(?:已经|已)?(?:完成|返回)[。！,， ]*)?"
            r"(?:我(?:会|将|再|先|接下来会|正在|会先)?|稍后|接下来|正在)"
            r"(?:先|再|稍后|继续)?(?:核对|核实|检查|整理|验证|处理|发给你|把结果发给你)[^。！？!?\n]{0,72}[。！!]?"
            r"|(?:I(?:'ll|’ll| will| am|’m|'m) (?:now |first )?(?:check|verify|review|send|prepare|work|follow up|look into)[^.!?\n]{0,96}[.!]?)",
            text.strip(),
            re.I,
        )
    )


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
