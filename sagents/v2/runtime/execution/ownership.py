"""Local execution ownership shared with every inline Team task.

Revocation is monotonic: cancelling an obsolete worker must not turn its
recoverable Run tree into terminal failures via an unfenced control runtime.
Durable ownership remains the Scheduler's lease/fence, never this local flag.
"""

from contextvars import ContextVar
from dataclasses import dataclass
from contextlib import asynccontextmanager, contextmanager

from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error


@dataclass
class ExecutionOwnership:
    revoked: bool = False
    run_id: str | None = None
    supports_deferred_work: bool = False


_INLINE_DEFER: ContextVar[bool | None] = ContextVar("sage_inline_defer", default=None)


# Each entry tracks the runnable siblings of one delegation ancestor.
_DELEGATION_BRANCHES: ContextVar[tuple[tuple[set[int], int], ...]] = ContextVar(
    "sage_delegation_branches", default=(),
)


_YIELD_SLOT = ContextVar("sage_delegation_yield_slot", default=None)


@contextmanager
def delegation_branch_scope(active: set[int], index: int, yield_slot=None):
    slot_token = _YIELD_SLOT.set(yield_slot)
    token = _DELEGATION_BRANCHES.set((*_DELEGATION_BRANCHES.get(), (active, index)))
    try:
        yield
    finally:
        _YIELD_SLOT.reset(slot_token)
        active.discard(index)
        _DELEGATION_BRANCHES.reset(token)


@asynccontextmanager
async def model_retry_wait_scope():
    """A branch in model backoff does not keep its sibling in the worker."""
    branches = _DELEGATION_BRANCHES.get()
    if not branches:
        yield
        return
    active, index = branches[-1]
    active.discard(index)
    try:
        yield_slot = _YIELD_SLOT.get()
        if yield_slot is None:
            yield
        else:
            async with yield_slot():
                yield
    finally:
        active.add(index)


@contextmanager
def deferred_work_scope(enabled: bool):
    token = _INLINE_DEFER.set(enabled)
    try:
        yield
    finally:
        _INLINE_DEFER.reset(token)


def can_defer_run(run_id: str, *, model_retry: bool = False) -> bool:
    ownership = ACTIVE_OWNERSHIP.get()
    inline = _INLINE_DEFER.get()
    return bool(
        ownership is not None and not ownership.revoked
        and ownership.supports_deferred_work
        and (inline if inline is not None else ownership.run_id == run_id)
        and (
            not model_retry
            or not any(
                any(peer != index for peer in active)
                for active, index in _DELEGATION_BRANCHES.get()
            )
        )
    )


ACTIVE_OWNERSHIP: ContextVar[ExecutionOwnership | None] = ContextVar(
    "sage_execution_ownership", default=None
)


def is_lease_loss(error: BaseException | RuntimeErrorInfo) -> bool:
    info = error.info if isinstance(error, SageV2Error) else error
    return isinstance(info, RuntimeErrorInfo) and info.code in {
        "scheduler.fence_rejected",
        "scheduler.lease_expired",
    }


def revoke_ownership() -> None:
    ownership = ACTIVE_OWNERSHIP.get()
    if ownership is not None:
        ownership.revoked = True


def require_execution_ownership() -> None:
    ownership = ACTIVE_OWNERSHIP.get()
    if ownership is not None and ownership.revoked:
        raise SageV2Error(
            RuntimeErrorInfo(
                code="scheduler.fence_rejected",
                category=ErrorCategory.CONFLICT,
                message="execution ownership was revoked; recover under a fresh lease",
                safe_to_resume=True,
            )
        )
