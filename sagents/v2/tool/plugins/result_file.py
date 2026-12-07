"""Bound large textual Tool outputs without discarding their complete result."""

import hashlib
import json

from pydantic import TypeAdapter

from sagents.v2.contracts.items import JsonBlock, TextBlock
from sagents.v2.tool.decorated import ToolInvocation
from sagents.v2.tool.contracts import ToolCall, ToolExecutionResult
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.runtime.observability.logs import get_logger

LOGGER = get_logger(__name__)
_RESULT_JSON = TypeAdapter(ToolExecutionResult)


class FileToolResultProcessor:
    plugin_id = "sage.tool.result-processor.file"
    name = "Tool result file offload"
    description = "Saves oversized Tool results in the bound workspace and returns a bounded preview."

    def __init__(self, *, max_inline_characters: int = 12_000):
        if type(max_inline_characters) is not int or max_inline_characters < 1:
            raise ValueError("max_inline_characters must be a positive integer")
        self.max_inline_characters = max_inline_characters

    async def process(
        self, result: ToolExecutionResult, *, call: ToolCall,
        context: RequestContext, runtime=None,
    ) -> ToolExecutionResult:
        if result.metadata.get("result_offloaded"):
            return result
        preview_parts = []
        characters = 0
        first = True
        for block in result.content:
            if not isinstance(block, (TextBlock, JsonBlock)):
                continue
            if not first:
                if characters < self.max_inline_characters:
                    preview_parts.append("\n")
                characters += 1
            first = False
            part = block.text if isinstance(block, TextBlock) else json.dumps(block.value, ensure_ascii=False)
            remaining = self.max_inline_characters - characters
            if remaining > 0:
                preview_parts.append(part[:remaining])
            characters += len(part)
            del part
        if characters <= self.max_inline_characters:
            return result
        logger = LOGGER.bind(run_id=call.owner_run_id, tool_call_id=call.tool_call_id)
        if runtime is None:
            logger.warning("tool.result.offload_unavailable", "No bound workspace for Tool result offload",
                           attributes={"original_characters": characters})
            return result
        # Hash both identity and content: parallel calls, retries and tenants
        # cannot collide or inject paths. All I/O uses signed sandbox grants.
        full = _RESULT_JSON.dump_json(result, indent=2)
        digest = hashlib.sha256(f"{call.owner_run_id}\0{call.tool_call_id}\0".encode())
        digest.update(full)
        relative_path = f".sage/tool-results/{digest.hexdigest()}.json"
        try:
            invocation = ToolInvocation(call, context)
            write_bytes = getattr(runtime, "write_bytes", None)
            if callable(write_bytes):
                path = await write_bytes(relative_path, full, invocation)
            else:
                path = await runtime.write_text(relative_path, full.decode(), invocation)
        except Exception:
            # Execution already happened. Never turn a storage error into a
            # failed Tool call that the Agent might execute again, or discard
            # the original output. The normal durable result remains intact.
            logger.warning("tool.result.offload_failed", "Could not save Tool result; preserving complete result",
                           attributes={"original_characters": characters})
            return result
        del full
        notice = (
            f"[Tool result {'failed' if result.error else 'succeeded'}; full output saved]\n"
            f"Original characters: {characters}. Full result: {path}\n"
            "Read selected line ranges or extract needed fields with shell; avoid reading the whole file.\n"
            "The preview above may end inside a value.\n"
        )
        preview = "".join(preview_parts) + "\n\n" + notice
        # Keep file reads machine-readable, with receipt bounds describing only
        # COMPLETE lines actually delivered to the model. A cut JSON preview
        # hides its line metadata and makes verified incremental reads impossible.
        structured = None
        if call.tool_name == "file_read" and len(result.content) == 1 and isinstance(result.content[0], JsonBlock):
            value = result.content[0].value
            if (isinstance(value, dict) and value.get("status") == "success"
                    and isinstance(value.get("content"), str)
                    and type(value.get("start_line")) is int and type(value.get("end_line")) is int):
                body = value["content"]
                lines = body[:self.max_inline_characters].splitlines()
                if len(body) > self.max_inline_characters and lines:
                    # Any line extending beyond the character budget cannot fit.
                    lines.pop()
                first, low, high = value["start_line"], 0, len(lines)
                def page(count):
                    return {**value, "content": "\n".join(lines[:count]),
                            "end_line": first + count - 1, "requested_end_line": value["end_line"],
                            "remaining_start_line": first + count, "truncated": True,
                            "full_result": path,
                            "reading": "Read remaining_start_line through requested_end_line in smaller ranges."}
                while low < high:
                    middle = (low + high + 1) // 2
                    if len(json.dumps(page(middle), ensure_ascii=False)) <= self.max_inline_characters:
                        low = middle
                    else:
                        high = middle - 1
                if low:
                    structured = JsonBlock(value=page(low))
        media = tuple(b for b in result.content if not isinstance(b, (TextBlock, JsonBlock)))
        logger.info("tool.result.offloaded", "Saved oversized Tool result",
                    attributes={"original_characters": characters, "inline_characters": len(preview),
                                "preview_characters": self.max_inline_characters,
                                "max_inline_characters": self.max_inline_characters})
        return result.model_copy(update={
            "content": (structured or TextBlock(text=preview), *media),
            "metadata": {**result.metadata, "result_offloaded": True,
                         "context_reference": {"path": path, "original_characters": characters}},
        })
