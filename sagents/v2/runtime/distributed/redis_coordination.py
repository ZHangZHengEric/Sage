"""Bounded Redis guards checked in the transaction that publishes a mutation."""

from __future__ import annotations

import asyncio
import hashlib
from contextvars import ContextVar
from dataclasses import dataclass
import time
import uuid

from anyio import CancelScope

from sagents.v2.runtime.observability.logs import get_logger
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error


def is_redis_transport_error(error: Exception) -> bool:
    # Redis is an optional backend. Its transport errors do not inherit from
    # the built-in ConnectionError or TimeoutError.
    try:
        from redis import exceptions
    except ModuleNotFoundError as exc:
        if exc.name != "redis":
            raise
        return False
    return isinstance(error, (exceptions.ConnectionError, exceptions.TimeoutError)) and not isinstance(
        error, (exceptions.AuthenticationError, exceptions.AuthorizationError),
    )


def coordination_error(message, *, code="scheduler.fence_rejected", retryable=False):
    return SageV2Error(
        RuntimeErrorInfo(
            code=code,
            category=ErrorCategory.CONFLICT,
            message=message,
            safe_to_resume=True,
            retryable=retryable,
        )
    )


@dataclass(frozen=True)
class RedisMutationFence:
    redis_url: str
    key: str
    token: str


active_worker_fence: ContextVar[RedisMutationFence | None] = ContextVar(
    "distributed_redis_worker_fence", default=None
)


async def watch_fence(pipe, fence):
    await pipe.watch(fence.key)
    if await pipe.get(fence.key) != fence.token:
        raise coordination_error(
            "Distributed mutation ownership expired or was replaced"
        )


class RedisGuard:
    """One short operation, with renewal and compare-and-delete cleanup.

    A guard does not authorize a write by itself: callers must WATCH its key
    and compare its token inside every authoritative Redis transaction.
    """

    def __init__(self, redis, key, *, ttl_seconds=30, wait_seconds=10, operation=None, identity=None):
        self.redis, self.key = redis, key
        self.ttl_seconds, self.wait_seconds = ttl_seconds, wait_seconds
        self.token = uuid.uuid4().hex
        self.operation, self.identity = operation, identity
        if operation:
            self.token = f"{operation}:{self.token}"
        self._renewal = None

    async def __aenter__(self):
        self._started = time.monotonic()
        deadline = self._started + self.wait_seconds
        while not await self.redis.set(
            self.key, self.token, nx=True, px=max(1, int(self.ttl_seconds * 1000))
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if self.operation:
                    await self._log_timeout()
                raise coordination_error(
                    "Timed out waiting for a distributed mutation",
                    code="runtime.coordination_busy",
                    retryable=True,
                )
            await asyncio.sleep(min(0.05, remaining))
        self._acquired = time.monotonic()
        self._renewal = asyncio.create_task(self._renew())
        return self

    @staticmethod
    def _holder_id(token):
        # Never log the ownership token that authorizes a fenced write.
        return hashlib.sha256(token.encode()).hexdigest()[:16]

    async def _log_timeout(self):
        from redis.exceptions import RedisError

        wait_ms = round((time.monotonic() - self._started) * 1000, 3)
        try:
            async with asyncio.timeout(min(0.1, self.wait_seconds)):
                holder = await self.redis.get(self.key)
        except (RedisError, OSError):
            holder = None
        if isinstance(holder, bytes):
            holder = holder.decode("ascii", errors="replace")
        source, separator, _ = (holder or "").partition(":")
        get_logger(__name__).warning(
            "session.redis.guard_timeout", "Timed out waiting for the session store guard",
            guard=self.identity, operation=self.operation, wait_ms=wait_ms,
            holder_id=self._holder_id(holder) if holder else None,
            holder_operation=source if separator else None, error_code="runtime.coordination_busy",
        )

    async def _renew(self):
        from redis.exceptions import WatchError

        try:
            while True:
                await asyncio.sleep(self.ttl_seconds / 3)
                try:
                    async with self.redis.pipeline() as pipe:
                        await watch_fence(pipe, self)
                        pipe.multi()
                        pipe.pexpire(self.key, max(1, int(self.ttl_seconds * 1000)))
                        await pipe.execute()
                except WatchError:
                    continue
        except Exception:
            # Never recreate an expired guard. Every actual write checks it.
            return

    async def __aexit__(self, *exc):
        from redis.exceptions import RedisError, WatchError

        async def release():
            if self._renewal is not None:
                self._renewal.cancel()
                await asyncio.gather(self._renewal, return_exceptions=True)
            for _ in range(5):
                try:
                    async with self.redis.pipeline() as pipe:
                        await pipe.watch(self.key)
                        if await pipe.get(self.key) == self.token:
                            pipe.multi()
                            pipe.delete(self.key)
                            await pipe.execute()
                    return
                except WatchError:
                    # An in-flight renewal can settle after its task is
                    # cancelled. Recheck ownership before retrying cleanup.
                    continue
                except (RedisError, OSError, TimeoutError):
                    return  # TTL remains the fallback on transport failure.

        cleanup = asyncio.create_task(release())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            with CancelScope(shield=True):
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
            raise
        finally:
            if self.operation:
                wait_ms = round((self._acquired - self._started) * 1000, 3)
                held_ms = round((time.monotonic() - self._acquired) * 1000, 3)
                logger = get_logger(__name__)
                log = logger.info if max(wait_ms, held_ms) >= 100 else logger.debug
                log("session.redis.guard_released", "Session store guard finished",
                    guard=self.identity, operation=self.operation, holder_id=self._holder_id(self.token),
                    wait_ms=wait_ms, held_ms=held_ms, duration_ms=wait_ms + held_ms)
