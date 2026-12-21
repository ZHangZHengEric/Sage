"""Redis Job registry with node-owned runners and fenced output publication.

Jobs remain on the node that owns their sandbox. Other nodes can observe and
cancel them. An expired owner fails the Job; arbitrary commands are never replayed.
"""
from __future__ import annotations

from typing import Any
from collections.abc import Callable

import asyncio
import base64
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import logging
import uuid

from sagents.v2.contracts.common import new_id
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.jobs import (
    JobCursor, JobHandle, JobOutputChunk, JobPauseBehavior, JobSnapshot, JobState,
)
from sagents.v2.runtime.execution.jobs.plugins._shared.runtime import JobRuntimeState, TERMINAL_JOB_STATES
from sagents.v2.runtime.distributed.redis_coordination import RedisGuard, active_worker_fence, watch_fence


class RedisDistributedJobRuntime(JobRuntimeState):
    plugin_id = "sage.job.redis-distributed"
    name = "Redis distributed Job runtime"
    description = "Shared Job state, byte output, global quotas and remote cancellation."

    def __init__(self, runners=None, *, redis_url, key_prefix="sage:jobs:{distributed}",
                 lease_seconds=30, poll_interval_seconds=0.05, **limits):
        super().__init__(runners or {}, **limits)
        if not redis_url or not key_prefix or min(lease_seconds, poll_interval_seconds) <= 0:
            raise ValueError("Redis URL, prefix and positive Job lease/poll interval are required")
        self.redis_url, self.key_prefix = redis_url, key_prefix
        self.lease_seconds, self.poll_interval_seconds = lease_seconds, poll_interval_seconds
        self._redis = None
        self._redis_ready = False
        self._redis_init_lock = asyncio.Lock()
        self._admission_lock = asyncio.Lock()
        self._registry_lock = asyncio.Lock()
        self._local_jobs = {}
        self._local_tokens = {}
        self._node = uuid.uuid4().hex
        self._close_task = None
        self._transport_closed = False

    async def _client(self):
        async with self._redis_init_lock:
            if self._transport_closed:
                raise self._error("job.runtime_closed", ErrorCategory.CANCELLED, "Job runtime is closed")
            if self._redis is None:
                from redis.asyncio import Redis
                self._redis = Redis.from_url(self.redis_url, decode_responses=True,
                    socket_connect_timeout=5, socket_timeout=5)
            if not self._redis_ready:
                memory = await self._redis.info("memory")
                persistence = await self._redis.info("persistence")
                if memory.get("maxmemory_policy") != "noeviction" or not persistence.get("aof_enabled"):
                    raise ValueError("Distributed Jobs require Redis noeviction and AOF persistence")
                self._redis_ready = True
        return self._redis

    async def capabilities(self):
        return (await super().capabilities()).model_copy(update={
            "durable_across_process_restart": True, "supports_reconnect": True,
            "supports_adoption": False, "multi_process_writes": True,
            "supports_remote_cancel": True})

    async def start(self, context, dependencies):
        await self._mutate(lambda rows, now: (None, None))
        return {"execution.job-runtime": self}

    def _output_key(self, job_id):
        return self.key_prefix + ":output:" + job_id

    def _output_index_key(self, job_id):
        return self.key_prefix + ":output-offsets:" + job_id

    def _inspect_key(self):
        return self.key_prefix + ":inspect:v1"

    @staticmethod
    def _inspect_prefix(epoch):
        return '{"inspect_epoch":"' + epoch + '",'

    def _next_sweep(self, rows):
        terminal = [row for row in rows.values() if row["state"] in TERMINAL_JOB_STATES]
        over_quota = (len(terminal) > self._max_retained_terminal_jobs
                      or sum(row["output_cursor"]["offset"] for row in terminal)
                      > self._max_retained_output_bytes)
        terminal_age = self._output_reconnect_window.total_seconds()
        if not over_quota:
            terminal_age = max(terminal_age, self._terminal_ttl.total_seconds())
        return min(
            min((datetime.fromisoformat(row["updated_at"]).timestamp() + terminal_age
                 for row in terminal), default=float("inf")),
            min((row["lease_until"] for row in rows.values() if row["state"] not in TERMINAL_JOB_STATES),
                default=float("inf")),
        )

    def _limits(self):
        return [self._max_concurrent, self._max_admitted, self._max_job_output_bytes,
            self._max_job_output_chunks, self._max_buffered_output_bytes,
            self._max_buffered_output_chunks, self._terminal_ttl.total_seconds(),
            self._max_retained_terminal_jobs, self._max_retained_output_bytes,
            self._output_reconnect_window.total_seconds(), self.lease_seconds]

    def _encode_rows(self, state, epoch):
        # Fixed capacity leaves space for cursor, chunk count and timestamp
        # growth without shifting the byte ranges of unrelated Jobs.
        header = json.dumps({key: value for key, value in state.items() if key != "rows"},
                            separators=(",", ":"), sort_keys=True)
        parts = [self._inspect_prefix(epoch), header[1:-1], ',"rows":{']
        position = sum(map(len, parts))
        spans = {"@epoch": epoch}
        for index, (job_id, row) in enumerate(state["rows"].items()):
            key = ("," if index else "") + json.dumps(job_id) + ":"
            value = json.dumps(row, separators=(",", ":"), sort_keys=True) + " " * 64
            position += len(key)
            spans[job_id] = json.dumps([position, position + len(value) - 1])
            parts.extend((key, value))
            position += len(value)
        parts.append("}}")
        return "".join(parts), spans

    async def _mutate(self, operation, *, admission=False):
        from redis.exceptions import ResponseError, WatchError
        redis = await self._client()
        key = self.key_prefix + ":state"
        writer_key = self.key_prefix + ":registry-writer"
        for attempt in range(100):
            # A heartbeat rewriting a large legacy registry must eventually
            # finish even when another node is continuously publishing chunks.
            guard = RedisGuard(redis, writer_key) if attempt else nullcontext()
            async with self._registry_lock, guard as writer, redis.pipeline() as pipe:
                try:
                    await pipe.watch(key)
                    if writer is not None:
                        await watch_fence(pipe, writer)
                    else:
                        await pipe.watch(writer_key)
                        if await pipe.exists(writer_key):
                            continue
                    if admission and (fence := active_worker_fence.get()) is not None:
                        if fence.redis_url != self.redis_url:
                            raise ValueError("Job and worker fencing must use the same Redis URL")
                        await watch_fence(pipe, fence)
                    raw = await pipe.get(key)
                    state = json.loads(raw) if raw else {"format_version": "sage.redis-jobs/v1", "limits": self._limits(), "rows": {}}
                    if state.get("format_version") != "sage.redis-jobs/v1":
                        raise ValueError("Unsupported distributed Job state format")
                    if state["limits"] != self._limits():
                        raise ValueError("Distributed Job instances must use identical shared limits")
                    seconds, micros = await redis.time()
                    now = seconds + micros / 1e6
                    rows = state["rows"]
                    occupied = sum(row["state"] in {JobState.RUNNING, JobState.STOPPING} for row in rows.values())
                    # The cursor is the only nested field changed in place.
                    original_rows = {
                        job_id: row | {"output_cursor": dict(row["output_cursor"])}
                        for job_id, row in rows.items()
                    }
                    removed = self._sweep(rows, now)
                    operation_error = None
                    try:
                        result, output = operation(rows, now)
                    except Exception as exc:
                        if raw is None:
                            raise
                        # Persist expiration even when the requested Job has
                        # just expired. Roll back any partial operation first.
                        state = json.loads(raw)
                        rows = state["rows"]
                        removed = self._sweep(rows, now)
                        result, output, operation_error = None, None, exc
                    removed.extend(set(original_rows).difference(rows).difference(removed))
                    epoch = state.pop("inspect_epoch", "")
                    index = self._inspect_key()
                    indexed = bool(raw and epoch and raw.startswith(self._inspect_prefix(epoch))
                                   and await pipe.hget(index, "@epoch") == epoch)
                    if not indexed or rows != original_rows or output or removed:
                        epoch = uuid.uuid4().hex
                        encoded, spans = self._encode_rows(state, epoch)
                        pipe.multi()
                        pipe.set(key, encoded)
                        layout = self.key_prefix + ":output-layout"
                        pipe.delete(layout)
                        spans["@bytes"] = sum(row["output_cursor"]["offset"] for row in rows.values())
                        spans["@chunks"] = sum(row["chunks"] for row in rows.values())
                        pipe.hset(layout, mapping=spans)
                        if not indexed:
                            pipe.delete(index)
                        elif removed:
                            pipe.hdel(index, *("job:" + job_id for job_id in removed))
                        projected = {"job:" + job_id: json.dumps(self._inspection_row(row), separators=(",", ":"))
                                     for job_id, row in rows.items()
                                     if not indexed or row != original_rows.get(job_id)}
                        projected.update({"@epoch": epoch, "@sweep": self._next_sweep(rows),
                                          "@limits": json.dumps(self._limits())})
                        pipe.hset(index, mapping=projected)
                        updated_occupied = sum(row["state"] in {JobState.RUNNING, JobState.STOPPING}
                                               for row in rows.values())
                        if raw is None or updated_occupied != occupied:
                            pipe.set(self.key_prefix + ":occupied", updated_occupied)
                        for job_id in removed:
                            pipe.delete(self._output_key(job_id), self._output_index_key(job_id))
                            pipe.delete(self.key_prefix + ":worker:" + job_id)
                        for job_id, row in rows.items():
                            if job_id not in original_rows or any(original_rows[job_id][field] != row[field]
                                                                 for field in ("owner", "state", "lease_until")):
                                pipe.set(self.key_prefix + ":worker:" + job_id, json.dumps({
                                    "owner": row["owner"], "state": row["state"], "lease_until": row["lease_until"]}))
                        if output:
                            job_id, chunk = output
                            pipe.rpush(self._output_key(job_id), json.dumps(chunk, separators=(",", ":")))
                            pipe.zadd(self._output_index_key(job_id), {str(rows[job_id]["chunks"] - 1): chunk["offset"]})
                            # The index is derived. A failed index command
                            # must not turn a committed output into a failed Job.
                            committed = await pipe.execute(raise_on_error=False)
                            for response in committed[:-1]:
                                if isinstance(response, ResponseError):
                                    raise response
                        else:
                            await pipe.execute()
                    if operation_error is not None:
                        raise operation_error
                    return result
                except WatchError:
                    continue
        raise SageV2Error(RuntimeErrorInfo(code="job.coordination_busy", category=ErrorCategory.CONFLICT,
            message="Job registry is busy; retry", retryable=True, safe_to_resume=True))

    def _sweep(self, rows, now):
        for row in rows.values():
            if row["state"] not in TERMINAL_JOB_STATES and row["lease_until"] <= now:
                row.update(state=JobState.FAILED.value, updated_at=self._date(now),
                    error=RuntimeErrorInfo(code="job.worker_lost", category=ErrorCategory.RESOURCE_LOST,
                        message="Job worker lease expired; the command was not replayed",
                        safe_to_resume=False).model_dump(mode="json"))
        terminal = sorted((r for r in rows.values() if r["state"] in TERMINAL_JOB_STATES),
            key=lambda r: (r["updated_at"], r["job_id"]))
        retained_count = len(terminal)
        retained_bytes = sum(r["output_cursor"]["offset"] for r in terminal)
        removed = []
        for row in terminal:
            age = now - datetime.fromisoformat(row["updated_at"]).timestamp()
            if age < self._output_reconnect_window.total_seconds():
                continue
            if (age >= self._terminal_ttl.total_seconds()
                    or retained_count > self._max_retained_terminal_jobs
                    or retained_bytes > self._max_retained_output_bytes):
                removed.append(row["job_id"])
                retained_count -= 1
                retained_bytes -= row["output_cursor"]["offset"]
        for job_id in removed:
            del rows[job_id]
        return removed

    @staticmethod
    def _date(now):
        return datetime.fromtimestamp(now, timezone.utc).isoformat()

    def _get(self, rows, job_id):
        if job_id not in rows:
            raise self._error("job.not_found", ErrorCategory.VALIDATION, f"Job {job_id!r} was not found")
        return rows[job_id]

    @staticmethod
    def _inspection_row(row):
        return {key: value for key, value in row.items() if key in JobSnapshot.model_fields}

    @classmethod
    def _snapshot_record(cls, row):
        return JobSnapshot.model_validate(cls._inspection_row(row))

    async def submit(self, spec):
        async with self._admission_lock:
            return await self._submit(spec)

    async def _submit(self, spec):
        self._ensure_open()
        runner = self._owner_runners.get((spec.owner_run_id, spec.kind)) or self._runners.get(spec.kind)
        token, job_id = uuid.uuid4().hex, new_id("job")
        fingerprint = hashlib.sha256(json.dumps(spec.model_dump(mode="json"), sort_keys=True,
                                               separators=(",", ":")).encode()).hexdigest()
        def admit(rows, now):
            for row in rows.values():
                if row["spec"]["owner_run_id"] == spec.owner_run_id and row["spec"]["idempotency_key"] == spec.idempotency_key:
                    if row["spec"]["fingerprint"] != fingerprint:
                        raise self._error("job.idempotency_conflict", ErrorCategory.CONFLICT, "Job idempotency key has different input")
                    return self._snapshot_record(row), None
            if runner is None:
                raise self._error("job.kind_unsupported", ErrorCategory.VALIDATION, f"No runner registered for {spec.kind!r}")
            if spec.pause_behavior == JobPauseBehavior.SUSPEND:
                raise self._error("job.pause_behavior_unsupported", ErrorCategory.VALIDATION, "Local commands cannot be frozen across nodes")
            if (sum(r["state"] not in TERMINAL_JOB_STATES for r in rows.values()) >= self._max_admitted
                    or len(rows) >= self._max_admitted + self._max_retained_terminal_jobs):
                raise SageV2Error(RuntimeErrorInfo(code="job.queue_full", category=ErrorCategory.RATE_LIMITED,
                    message="Shared Job admission capacity is full", retryable=True, safe_to_resume=True))
            row = JobSnapshot(job_id=job_id, owner_run_id=spec.owner_run_id, kind=spec.kind,
                state=JobState.CREATED, pause_behavior=spec.pause_behavior,
                execution_affinity=spec.execution_affinity,
                output_cursor=JobCursor(job_id=job_id), created_at=datetime.fromtimestamp(now, timezone.utc), updated_at=datetime.fromtimestamp(now, timezone.utc)).model_dump(mode="json")
            row.update(spec={"owner_run_id": spec.owner_run_id, "idempotency_key": spec.idempotency_key,
                             "fingerprint": fingerprint}, owner=token, node=self._node,
                lease_until=now + self.lease_seconds, chunks=0)
            rows[job_id] = row
            return self._snapshot_record(row), None
        snapshot = await self._mutate(admit, admission=True)
        if snapshot.job_id == job_id:
            task = asyncio.create_task(self._execute_shared(job_id, token, spec, runner), name=f"sage-redis-job:{job_id}")
            self._local_jobs[job_id] = task
            self._local_tokens[job_id] = token
            def settled(done):
                self._local_jobs.pop(job_id, None)
                self._local_tokens.pop(job_id, None)
            task.add_done_callback(settled)
        return JobHandle.model_validate(snapshot.model_dump(include=set(JobHandle.model_fields)))

    def _owned(self, rows, job_id, token, now):
        row = self._get(rows, job_id)
        if row["owner"] != token or row["lease_until"] <= now or row["state"] in TERMINAL_JOB_STATES:
            raise self._error("job.fence_rejected", ErrorCategory.RESOURCE_LOST, "Job worker no longer owns publication")
        return row

    async def _append_by_id(self, job_id, append):
        from redis.exceptions import ResponseError, WatchError

        redis = await self._client()
        key = self.key_prefix + ":state"
        layout = self.key_prefix + ":output-layout"
        writer_key = self.key_prefix + ":registry-writer"
        for _ in range(32):
            async with self._registry_lock, redis.pipeline() as pipe:
                try:
                    await pipe.watch(key, writer_key)
                    if await pipe.exists(writer_key):
                        await asyncio.sleep(0.005)
                        continue
                    epoch, span, used, chunks = await pipe.hmget(layout, ("@epoch", job_id, "@bytes", "@chunks"))
                    if not epoch or not span:
                        return False
                    prefix = self._inspect_prefix(epoch)
                    if await pipe.getrange(key, 0, len(prefix) - 1) != prefix:
                        return False
                    start, end = json.loads(span)
                    raw = await pipe.getrange(key, start, end)
                    indexed, sweep = await pipe.hmget(self._inspect_key(), ("@epoch", "@sweep"))
                    seconds, micros = await pipe.time()
                    now = seconds + micros / 1e6
                    if indexed != epoch or now >= float(sweep):
                        return False
                    row = json.loads(raw)
                    before = row["output_cursor"]["offset"]
                    _, output = append({job_id: row}, now, int(used), int(chunks))
                    encoded = json.dumps(row, separators=(",", ":"), sort_keys=True)
                    if len(encoded) > end - start + 1:
                        return False
                    pipe.multi()
                    pipe.setrange(key, start, encoded.ljust(end - start + 1))
                    pipe.hset(self._inspect_key(), "job:" + job_id, json.dumps(self._inspection_row(row), separators=(",", ":")))
                    if output:
                        _, chunk = output
                        pipe.hincrby(layout, "@bytes", chunk["next_offset"] - before)
                        pipe.hincrby(layout, "@chunks", 1)
                        pipe.rpush(self._output_key(job_id), json.dumps(chunk, separators=(",", ":")))
                        pipe.zadd(self._output_index_key(job_id), {str(row["chunks"] - 1): before})
                    responses = await pipe.execute(raise_on_error=False)
                    for response in responses[:-1] if output else responses:
                        if isinstance(response, ResponseError):
                            raise response
                    return True
                except WatchError:
                    continue
        return False

    async def _execute_shared(self, job_id, token, spec, runner):
        cancel_event = asyncio.Event()
        stop_requested = asyncio.Event()
        runner_task = None
        final_update: Callable[[Any], None] | None = None
        async def heartbeat():
            next_renewal = 0
            while True:
                await asyncio.sleep(min(self.poll_interval_seconds, self.lease_seconds / 3))
                # A small per-Job signal avoids polling the full bounded registry
                # for every running process. The CAS registry remains authoritative.
                signal = await (await self._client()).get(self.key_prefix + ":worker:" + job_id)
                status = json.loads(signal) if signal else None
                if status is None or status["owner"] != token:
                    cancel_event.set()
                    raise asyncio.CancelledError
                if status["state"] == JobState.STOPPING:
                    cancel_event.set()
                    stop_requested.set()
                loop_time = asyncio.get_running_loop().time()
                if loop_time < next_renewal:
                    continue
                def renew(rows, now):
                    row = self._owned(rows, job_id, token, now)
                    row["lease_until"] = now + self.lease_seconds
                    return True, None
                if not await self._mutate(renew):
                    cancel_event.set()
                    raise asyncio.CancelledError
                next_renewal = loop_time + self.lease_seconds / 3
        monitor = asyncio.create_task(heartbeat())
        stop_waiter = asyncio.create_task(stop_requested.wait())
        try:
            while True:
                if stop_requested.is_set():
                    raise asyncio.CancelledError
                occupied = await (await self._client()).get(self.key_prefix + ":occupied")
                if occupied is not None and int(occupied) >= self._max_concurrent:
                    if monitor.done():
                        await monitor
                    await asyncio.sleep(self.poll_interval_seconds)
                    continue
                def claim(rows, now):
                    row = self._owned(rows, job_id, token, now)
                    if row["state"] == JobState.STOPPING:
                        return "cancel", None
                    if sum(r["state"] in {JobState.RUNNING, JobState.STOPPING} for r in rows.values()
                           if r["job_id"] != job_id) >= self._max_concurrent:
                        return "wait", None
                    row.update(state=JobState.RUNNING.value, updated_at=self._date(now))
                    return "start", None
                decision = await self._mutate(claim)
                if decision == "cancel":
                    raise asyncio.CancelledError
                if decision == "start":
                    break
                if monitor.done():
                    await monitor
                await asyncio.sleep(self.poll_interval_seconds)
            async def emit(stream, data):
                if stream not in {"stdout", "stderr", "progress"} or not isinstance(data, bytes):
                    raise ValueError("Job output requires a supported stream and bytes")
                def append(rows, now, used_bytes, used_chunks):
                    row = self._owned(rows, job_id, token, now)
                    if row["state"] == JobState.STOPPING:
                        raise asyncio.CancelledError
                    size = row["output_cursor"]["offset"]
                    available = max(0, min(spec.max_output_bytes or self._max_job_output_bytes,
                        self._max_job_output_bytes) - size)
                    available = min(available, max(0, self._max_buffered_output_bytes - used_bytes))
                    if row["chunks"] >= self._max_job_output_chunks or used_chunks >= self._max_buffered_output_chunks:
                        available = 0
                    accepted = data[:available]
                    row["output_truncated"] |= len(accepted) < len(data)
                    row.update(updated_at=self._date(now))
                    if not accepted:
                        return None, None
                    row["output_cursor"]["offset"] += len(accepted)
                    row["chunks"] += 1
                    return None, (job_id, dict(job_id=job_id, stream=stream, offset=size,
                        next_offset=size+len(accepted), data=base64.b64encode(accepted).decode(), occurred_at=self._date(now)))
                if not await self._append_by_id(job_id, append):
                    await self._mutate(lambda rows, now: append(
                        rows, now, sum(r["output_cursor"]["offset"] for r in rows.values()),
                        sum(r["chunks"] for r in rows.values())))
            runner_task = asyncio.ensure_future(runner(spec, emit, cancel_event))
            done, _ = await asyncio.wait({runner_task, monitor, stop_waiter}, return_when=asyncio.FIRST_COMPLETED)
            if monitor in done:
                await monitor
                raise RuntimeError("Job heartbeat stopped")
            if stop_waiter in done:
                raise asyncio.CancelledError
            completion = await runner_task
            def complete(row):
                row.update(state=JobState.COMPLETED.value, exit_code=completion.exit_code,
                    usage=completion.usage.model_dump(mode="json"))
            final_update = complete
        except asyncio.CancelledError:
            def killed(row):
                row.update(state=JobState.KILLED.value)
            final_update = killed
        except Exception as exc:
            error = exc.info if isinstance(exc, SageV2Error) else RuntimeErrorInfo(
                code="job.runner_failed", category=ErrorCategory.PROVIDER_PERMANENT, message=str(exc), safe_to_resume=False)
            def failed(row):
                row.update(state=JobState.FAILED.value, error=error.model_dump(mode="json"))
            final_update = failed
        finally:
            cancel_event.set()
            async def cleanup():
                # Keep renewing while the actual process is reaped. STOPPING
                # still occupies a slot even when cleanup exceeds one lease.
                if runner_task is not None:
                    runner_task.cancel()
                    await asyncio.gather(runner_task, return_exceptions=True)
                monitor.cancel()
                stop_waiter.cancel()
                await asyncio.gather(monitor, stop_waiter, return_exceptions=True)
                if final_update is not None:
                    await self._finish(job_id, token, final_update)
            cleanup_task = asyncio.create_task(cleanup())
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    continue
            await cleanup_task

    async def _finish(self, job_id, token, update):
        def finish(rows, now):
            row = rows.get(job_id)
            if row and row["owner"] == token and row["lease_until"] > now and row["state"] not in TERMINAL_JOB_STATES:
                update(row)
                if row["state"] == JobState.COMPLETED and row.pop("cancel_requested", False):
                    row["state"] = JobState.KILLED.value
                row["updated_at"] = self._date(now)
            return None, None
        try:
            await self._mutate(finish)
        except Exception:
            # Do not regain ownership after a failed write; readers expire this lease.
            return

    async def _retry_read(self, job_id, operation, read):
        # Never wrap admission, runner execution, cancellation or publication.
        from redis.exceptions import AuthenticationError, AuthorizationError, ConnectionError, TimeoutError

        delays = (0.1, 0.3, 0.9)
        for attempt in range(len(delays) + 1):
            try:
                return await read()
            except (AuthenticationError, AuthorizationError):
                raise
            except (TimeoutError, ConnectionError) as exc:
                if attempt == len(delays):
                    code = "job.redis_read_timeout" if isinstance(exc, TimeoutError) else "job.redis_connection_failed"
                    raise SageV2Error(RuntimeErrorInfo(
                        code=code, category=ErrorCategory.PROVIDER_TRANSIENT,
                        message=f"Redis {operation} failed for Job {job_id} after {attempt + 1} attempts",
                        metadata={"job_id": job_id, "operation": operation, "attempts": attempt + 1},
                    )) from exc
                logging.getLogger(__name__).warning(
                    "Retrying Redis Job %s for %s after %s (retry %d)",
                    operation, job_id, type(exc).__name__, attempt + 1,
                )
                await asyncio.sleep(delays[attempt])

    async def find_job_id(self, *, owner_run_id, kind, idempotency_key):
        """Cold reconciliation only. A missing record never authorizes submission."""
        redis = await self._client()
        raw = await redis.get(self.key_prefix + ":state")
        if not raw:
            return None
        return next((row["job_id"] for row in json.loads(raw)["rows"].values()
                     if row["owner_run_id"] == owner_run_id and row["kind"] == kind
                     and row["spec"]["idempotency_key"] == idempotency_key), None)

    async def inspect(self, job_id):
        return await self._retry_read(job_id, "inspect", lambda: self._inspect_once(job_id))

    async def _inspect_once(self, job_id):
        redis = await self._client()
        # The matching prefix rejects stale projections after a legacy writer
        # reserializes the canonical registry with its original sorted keys.
        prefix_len = len(self._inspect_prefix("0" * 32))
        async with redis.pipeline(transaction=True) as pipe:
            pipe.getrange(self.key_prefix + ":state", 0, prefix_len - 1)
            pipe.hmget(self._inspect_key(), ("@epoch", "@sweep", "@limits", "job:" + job_id))
            pipe.time()
            prefix, (epoch, sweep, limits, row), (seconds, micros) = await pipe.execute()
        if epoch and sweep is not None and limits and prefix == self._inspect_prefix(epoch):
            if json.loads(limits) != self._limits():
                raise ValueError("Distributed Job instances must use identical shared limits")
            if seconds + micros / 1e6 < float(sweep):
                if row is not None:
                    return JobSnapshot.model_validate_json(row)
                self._get({}, job_id)
        return await self._mutate(lambda rows, now: (self._snapshot_record(self._get(rows, job_id)), None))

    async def wait(self, job_id):
        while True:
            snapshot = await self.inspect(job_id)
            if snapshot.state in TERMINAL_JOB_STATES:
                return snapshot
            await asyncio.sleep(self.poll_interval_seconds)

    async def cancel(self, job_id, *, force=False):
        def request(rows, now):
            row = self._get(rows, job_id)
            if row["state"] not in TERMINAL_JOB_STATES:
                row.update(state=JobState.STOPPING.value, cancel_requested=True, updated_at=self._date(now))
            return self._snapshot_record(row), None
        snapshot = await self._mutate(request)
        if snapshot.state in TERMINAL_JOB_STATES:
            return snapshot
        return await self.wait(job_id)

    async def _seek_output(self, redis, key, count, offset):
        # Legacy and mixed-version writers may not have indexed every chunk.
        left, right = 0, count
        while left < right:
            mid = (left + right) // 2
            raw = await redis.lindex(key, mid)
            if raw is None:  # The output was removed by retention.
                return count
            if json.loads(raw)["next_offset"] <= offset:
                left = mid + 1
            else:
                right = mid
        return left

    async def read_output(self, cursor, *, max_bytes=65536):
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        return await self._retry_read(
            cursor.job_id, "read_output", lambda: self._read_output_once(cursor, max_bytes)
        )

    async def _read_output_once(self, cursor, max_bytes):
        # One budget for the entire page, including its snapshot.
        snapshot = await self._inspect_once(cursor.job_id)
        stop = snapshot.output_cursor.offset
        if cursor.offset >= stop:
            return ()
        redis = await self._client()
        key = self._output_key(cursor.job_id)
        count = await redis.llen(key)
        from redis.exceptions import ResponseError
        try:
            positions = await redis.zrevrangebyscore(
                self._output_index_key(cursor.job_id), cursor.offset, "-inf", start=0, num=1
            )
        except ResponseError as exc:
            if "WRONGTYPE" not in str(exc):
                raise
            positions = ()
        first = None
        if positions and str(positions[0]).isdecimal():
            position = int(positions[0])
            raw = await redis.lindex(key, position) if position < count else None
            if raw is not None:
                candidate = json.loads(raw)
                if candidate["offset"] <= cursor.offset < candidate["next_offset"]:
                    first = candidate
        if first is None:
            position = await self._seek_output(redis, key, count, cursor.offset)
            raw = await redis.lindex(key, position) if position < count else None
            if raw is None:
                return ()
            first = json.loads(raw)

        chunks, remaining = [], min(max_bytes, stop - cursor.offset)
        pending = (first,)
        while pending:
            for chunk in pending:
                if chunk["offset"] >= stop or not remaining:
                    return tuple(chunks)
                start = max(0, cursor.offset - chunk["offset"])
                data = base64.b64decode(chunk["data"])[start:start + remaining]
                if data:
                    chunk.update(offset=chunk["offset"] + start, data=data)
                    chunk["next_offset"] = chunk["offset"] + len(data)
                    chunks.append(JobOutputChunk.model_validate(chunk))
                    remaining -= len(data)
                position += 1
            if not remaining or position >= count:
                break
            pending = tuple(json.loads(raw) for raw in await redis.lrange(key, position, min(position + 7, count - 1)))
        return tuple(chunks)

    async def list_run_jobs(self, run_id):
        return await self._mutate(lambda rows, now: (tuple(self._snapshot_record(r) for r in rows.values()
            if r["owner_run_id"] == run_id), None))

    async def handle_run_pause(self, run_id):
        jobs = await self.list_run_jobs(run_id)
        for job in jobs:
            if job.state not in TERMINAL_JOB_STATES and job.pause_behavior == JobPauseBehavior.CANCEL:
                await self.cancel(job.job_id)
        return await self.list_run_jobs(run_id)

    async def mark_orphaned(self, job_id):
        raise self._error("job.adoption_unsupported", ErrorCategory.VALIDATION, "Local processes cannot move between nodes")

    async def adopt(self, job_id, *, owner_run_id):
        raise self._error("job.adoption_unsupported", ErrorCategory.VALIDATION, "Local processes cannot move between nodes")

    async def purge_terminal(self, *, owner_run_id):
        def purge(rows, now):
            ids = [j for j, r in rows.items() if r["owner_run_id"] == owner_run_id and r["state"] in TERMINAL_JOB_STATES]
            for job_id in ids:
                del rows[job_id]
            return len(ids), None
        return await self._mutate(purge)

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_owned())
        await asyncio.shield(self._close_task)

    async def _close_owned(self):
        async with self._admission_lock:
            self._closed = True
            tasks = tuple(self._local_jobs.values())
            tokens = dict(self._local_tokens)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        def settle(rows, now):
            for row in rows.values():
                if (row["owner"] == tokens.get(row["job_id"])
                        and row["state"] not in TERMINAL_JOB_STATES):
                    row.update(state=JobState.KILLED.value, updated_at=self._date(now))
            return None, None
        try:
            if self._redis is not None:
                await self._mutate(settle)
        finally:
            self._transport_closed = True
            if self._redis is not None:
                await self._redis.aclose()
                self._redis = None
