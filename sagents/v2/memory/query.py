"""Memory recall-query port. Implementations live in plugins/recall_*.py."""

from __future__ import annotations

import asyncio
from typing import Protocol

from sagents.v2.contracts.errors import ErrorCategory, SageV2Error
from sagents.v2.runtime.observability.logs import get_logger

_LOGGER = get_logger(__name__)
MEMORY_QUERY_TIMEOUT_SECONDS = 5.0


async def generate_recall_query(generate, user_input, *, run_id, **options):
    """Bound the entire optional query-generation episode, including provider retries."""
    try:
        async with asyncio.timeout(MEMORY_QUERY_TIMEOUT_SECONDS):
            return await generate(user_input, run_id=run_id, **options)
    except TimeoutError:
        reason = "timeout"
    except ConnectionError:
        reason = "connection_error"
    except SageV2Error as exc:
        if exc.info.category not in {
            ErrorCategory.PROVIDER_TRANSIENT,
            ErrorCategory.RATE_LIMITED,
            ErrorCategory.PROVIDER_PERMANENT,
        } and not (
            exc.info.category == ErrorCategory.VALIDATION
            and exc.info.code in {
                "model.structured_output_invalid",
                "model.empty_semantic_response",
                "model.reasoning_only",
            }
        ):
            raise
        reason = exc.info.code
    _LOGGER.warning(
        "memory.query_fallback",
        "Using the original input for memory search",
        run_id=run_id,
        attributes={"reason": reason},
    )
    return user_input.strip()[:512]


class MemoryRecallQueryGenerator(Protocol):
    async def generate(
        self, user_input: str, *, run_id: str, language: str | None = None
    ) -> str: ...
