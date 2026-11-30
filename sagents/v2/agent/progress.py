"""Run-local evidence of repeated inspections, independent of read line ranges."""
from __future__ import annotations
import hashlib
import json
from collections.abc import Collection, Sequence
from sagents.v2.agent.state import AgentLoopCheckpointState
from sagents.v2.contracts.items import ContentBlock, JsonBlock
from sagents.v2.model.contracts import ModelMessage, ModelResponse
from sagents.v2.tool.contracts import ToolExecutionResult


def _has_pending_result(content: tuple[ContentBlock, ...]) -> bool:
    return any(
        isinstance(block, JsonBlock)
        and isinstance(block.value, dict)
        and (
            block.value.get("status") in ("queued", "pending", "running", "in_progress")
            or block.value.get("state") in ("queued", "pending", "running", "in_progress")
        )
        for block in content
    )


def inspection_progress(state: AgentLoopCheckpointState, response: ModelResponse, results: Sequence[ToolExecutionResult], read_tools: Collection[str]) -> AgentLoopCheckpointState:
    if not response.tool_calls:
        return state
    seen = list(state.inspection_evidence)
    evidence = {r.tool_call_id: r for r in results}
    inspections_only = True
    novel = False
    for call in response.tool_calls:
        result = evidence.get(call.tool_call_id)
        if result is None:
            continue
        if result.error:
            continue
        if call.name not in read_tools or _has_pending_result(result.content):
            inspections_only = False
            break
        contents = []
        for block in result.content:
            value = block.model_dump(mode='json')
            if value.get('kind') == 'json' and isinstance(value.get('value'), dict):
                payload = value['value']
                # The same content with different request ranges is not new evidence.
                value = payload.get('content', payload.get('entries', payload))
            contents.append(value)
        path = call.arguments.get('file_path', call.arguments.get('path', ''))
        digest = hashlib.sha256(json.dumps([call.name, path, contents], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if digest not in seen:
            novel = True
            seen.append(digest)
    return state.model_copy(update={
        'inspection_evidence': tuple(seen[-128:]),
        'no_progress_steps': state.no_progress_steps + 1 if inspections_only and not novel else 0,
    })


def repeated_cycles(values: Sequence[str]) -> int:
    for period in range(1, min(6, len(values) // 3) + 1):
        pattern = values[-period:]
        count = 1
        while len(values) >= (count + 1) * period and values[-(count + 1)*period:-count*period] == pattern:
            count += 1
        if count >= 3:
            return count
    return 1 if values else 0


def tool_cycle_fingerprint(
    response: ModelResponse, results: Sequence[ModelMessage],
) -> str | None:
    """Fingerprint settled calls and their visible results, independent of narration."""
    by_call = {message.tool_call_id: message.content for message in results}
    digest = hashlib.sha256()
    for call in response.tool_calls:
        content = by_call.get(call.tool_call_id)
        if not content or _has_pending_result(content):
            # An unfinished call or empty acknowledgement provides no evidence
            # of a loop. An ongoing job can legitimately return the same status.
            return None
        parts = (
            (call.name, call.arguments),
            *(block.model_dump(mode="json") for block in content),
        )
        for part in parts:
            digest.update(json.dumps(
                part, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8"))
            digest.update(b"\x00")
        digest.update(b"\x01")
    # Pre-upgrade checkpoints stored response hashes for tool steps here.
    # Keep them separate from the new settled-call signatures.
    return "tools:" + digest.hexdigest()
