"""Redis-to-SQL archive batches, compaction and retry acknowledgement."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from .redis_session import RedisSessionCoordination

from sagents.v2.runtime.observability.logs import get_logger
from .aggregate import _json
from .redis_metadata import _read_redis_fields_batched, metadata_index_keys

LOGGER = get_logger(__name__)
_MAX_COMPACTION_INPUT_BYTES = 8 * 1024 * 1024


class RedisArchiveProtocol:
    async def _archive_loop(self):
        while True:
            try:
                await self.archive_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if (task := asyncio.current_task()) is not None and task.cancelling():
                    raise asyncio.CancelledError from exc
                LOGGER.warning(
                    "session.redis.worker_failed",
                    "Session archive worker will retry",
                    attributes=self._failure_attributes(exc),
                )
            try:
                await asyncio.wait_for(self._wake.wait(), self.archive_interval_seconds)
            except TimeoutError:
                pass
            self._wake.clear()

    @staticmethod
    def _failure_attributes(exc):
        info = getattr(exc, "info", None)
        return {
            "error_type": type(exc).__name__,
            "error_code": getattr(info, "code", None),
            "error_message": getattr(info, "message", str(exc)),
        }

    async def archive_pending(self):
        await self._ensure_ready()
        async with self._archive_lock:
            pending = sorted(await self._redis.smembers(self._key("pending")))
            for sid in pending:
                try:
                    await self._archive_session(sid)
                except Exception as exc:
                    # Some SQL drivers report a cancelled query as a driver
                    # error. Let cancellation reach the archive worker.
                    if (task := asyncio.current_task()) is not None and task.cancelling():
                        raise asyncio.CancelledError from exc
                    LOGGER.warning(
                        f"session.{self.archive_backend}.archive_failed",
                        "SQL Session archive will retry",
                        session_id=sid,
                        attributes=self._failure_attributes(exc),
                    )

    async def finish_session_deletions(self, roots):
        """Wait for durable removal of tombstoned trees and their SQL archives."""
        if not roots:
            return
        await self._ensure_ready()
        async with self._archive_lock:
            pending = self._key("pending")
            # A child can remain pending after its root was already acknowledged.
            # The root marker travels with every tombstone until its own ack.

            async def find_tombstones():
                # Each tree deletion writes its root and children atomically.
                # Retry if a requested root changed during SSCAN, including a
                # deletion which added children behind the scan cursor.
                async with self._redis.pipeline() as guard:
                    await guard.watch(*(self._session_key(root) for root in roots))
                    matches = set()
                    root_ids = tuple(roots)
                    manifests = await _read_redis_fields_batched(self, [
                        ("hmget", self._session_key(root),
                         ("delete_id", "delete_manifest_id", "delete_members"))
                        for root in root_ids
                    ])
                    unindexed = set()
                    for root, (delete_id, manifest_id, members) in zip(root_ids, manifests, strict=True):
                        if delete_id and manifest_id == delete_id and members:
                            matches.update(json.loads(members))
                        else:
                            unindexed.add(root)
                    cursor = 0
                    while unindexed:
                        cursor, batch = await self._redis.sscan(pending, cursor=cursor, count=128)
                        headers = await _read_redis_fields_batched(self, [
                            ("hmget", self._session_key(sid), ("deleted", "delete_root"))
                            for sid in batch
                        ])
                        matches.update(
                            sid for sid, (deleted, root) in zip(batch, headers, strict=True)
                            if deleted == "1" and (sid in unindexed or root in unindexed)
                        )
                        if not cursor:
                            break
                    guard.multi()
                    guard.ping()
                    await guard.execute()
                    return matches

            for sid in await self._retry_transaction(find_tombstones):
                await self._archive_session(sid)
                if await self._redis.sismember(pending, sid):
                    raise self._storage_error(f"Session deletion is still pending: {sid}")

    async def _compact_hot(self, sid, fields):
        """Stage small immutable chunks, then atomically publish the new base."""
        encoded = await asyncio.to_thread(lambda: _json(self._decode_hot(fields)))
        token, parts = await self._stage_snapshot(encoded)
        snapshot_key = self._key(f"snapshot:{token}")
        key = self._session_key(sid)
        published = False

        async def publish():
            nonlocal published
            async with self._redis.pipeline() as pipe:
                await cast("RedisSessionCoordination", self)._owned(pipe)
                await pipe.watch(key)
                await pipe.watch(snapshot_key)
                if await pipe.hlen(snapshot_key) != parts:
                    raise self._storage_error(
                        "Redis snapshot staging expired before publication"
                    )
                if await pipe.hget(key, "base_snapshot") != fields.get("base_snapshot"):
                    return
                if not await pipe.exists(key) or await pipe.hget(key, "deleted") == "1":
                    return
                ttl = await pipe.pttl(key)
                pipe.multi()
                if ttl > 0:
                    pipe.pexpire(snapshot_key, ttl)
                else:
                    pipe.persist(snapshot_key)
                pipe.hset(
                    key,
                    mapping={
                        "base_snapshot": token,
                        "base_parts": parts,
                        "base_revision": fields["revision"],
                    },
                )
                obsolete = ["base", *(name for name in fields if name.startswith("d:"))]
                for start in range(0, len(obsolete), 128):
                    pipe.hdel(key, *obsolete[start : start + 128])
                await pipe.execute()
                published = True

        async with self._guard("session:" + sid, "compact_hot"):
            await self._retry_transaction(publish)
        if published and fields.get("base_snapshot"):
            await self._redis.delete(self._key(f"snapshot:{fields['base_snapshot']}"))

    async def _write_archive_snapshot(self, sid, fields):
        """Copy only revisions absent from SQL while its Session guard is held."""
        deleted = fields.get("deleted") == "1"
        if deleted:
            await self._archive.delete_archived_sessions((sid,))
        else:
            key = self._session_key(sid)
            previous = await self._archive.revision(sid)
            revision = int(fields["revision"])
            base = None
            if fields.get("base_revision") is None:
                # Inline snapshots predate the base revision field. An
                # acknowledged SQL head plus its next delta already locates
                # the journal suffix without downloading the old baseline.
                if previous is not None and (
                    previous == revision or await self._redis.hexists(key, f"d:{previous + 1}")
                ):
                    base_revision = previous
                else:
                    base = await self._archive_base(key, fields)
                    base_revision = int(base["sessions"][0]["revision"])
            else:
                base_revision = int(fields["base_revision"])
            attachment_key = self._key(f"attachments:{sid}")
            missing = set(await self._redis.hkeys(attachment_key))
            if missing and previous is not None:
                missing.difference_update(await self._archive.archived_attachment_ids(sid, missing))
            if previous is None or previous < base_revision:
                if "base_archive" in fields:
                    raise self._storage_error("Redis archive baseline is missing from SQL")
                # New sessions have a small initial base. Legacy compact snapshots
                # need a one-time baseline before their retained journal can append.
                if base is None:
                    base = await self._archive_base(key, fields)
                attachments = {}
                for identity in sorted(missing):
                    attachments[identity] = await self._read_archive_attachment(attachment_key, identity)
                await self._archive.archive_session(base, attachments)
                missing.clear()
                del attachments
                del base
                previous = base_revision
            for identity in sorted(missing):
                content = await self._read_archive_attachment(attachment_key, identity)
                await self._archive.archive_attachments(sid, {identity: content})

            batch, size = [], 0
            async for number, encoded, encoded_size in self._archive_delta_rows(key, sid, previous, revision):
                if batch and (
                    len(batch) >= self.archive_batch_rows
                    or size + encoded_size > self.archive_batch_bytes
                ):
                    await self._archive.archive_batch(sid, batch)
                    batch, size = [], 0
                    await asyncio.sleep(0)
                batch.append((number, encoded))
                size += encoded_size
            if batch:
                await self._archive.archive_batch(sid, batch)

    async def _archive_delta_rows(self, key, sid, previous, last):
        """Pipeline sizes and read bounded groups of immutable journal fields."""
        for start in range(previous + 1, last + 1, self.archive_batch_rows):
            stop = min(start + self.archive_batch_rows, last + 1)
            async with self._redis.pipeline(transaction=False) as pipe:
                for revision in range(start, stop):
                    pipe.hstrlen(key, f"d:{revision}")
                sizes = await pipe.execute()
            first, size = start, 0
            for revision, row_size in zip(range(start, stop), sizes, strict=True):
                if not row_size:
                    raise self._storage_error(f"Redis archive revision {revision} is missing for {sid}")
                if revision > first and size + row_size > self.archive_batch_bytes:
                    async for row in self._read_archive_delta_batch(key, sid, first, sizes[first - start:revision - start]):
                        yield row
                    first, size = revision, 0
                size += row_size
            async for row in self._read_archive_delta_batch(key, sid, first, sizes[first - start:]):
                yield row

    async def _read_archive_delta_batch(self, key, sid, start, sizes):
        revisions = range(start, start + len(sizes))
        values = await self._redis.hmget(key, [f"d:{revision}" for revision in revisions])
        for revision, value, size in zip(revisions, values, sizes, strict=True):
            if value is None:
                raise self._storage_error(f"Redis archive revision {revision} is missing for {sid}")
            yield revision, value, size

    async def _archive_base(self, key, fields):
        encoded = await self._read_snapshot_base(key, fields)
        if encoded is None:
            raise self._storage_error("Redis archive base changed during capture")
        return await asyncio.to_thread(json.loads, encoded)

    async def _read_compaction_input(self, key, fields):
        """Only materialize small Redis aggregates for opportunistic compaction."""
        if fields.get("deleted") == "1" or "base_archive" in fields or "base_revision" not in fields:
            return None
        first = int(fields["base_revision"]) + 1
        last = int(fields["revision"])
        if last - first + 1 < self.snapshot_interval:
            return None
        token = fields.get("base_snapshot")
        size = (
            int(fields["base_parts"]) * self.snapshot_chunk_chars * 4
            if token else await self._redis.hstrlen(key, "base")
        )
        if size > _MAX_COMPACTION_INPUT_BYTES:
            return None
        for start in range(first, last + 1, 128):
            async with self._redis.pipeline(transaction=False) as pipe:
                for revision in range(start, min(start + 128, last + 1)):
                    pipe.hstrlen(key, f"d:{revision}")
                size += sum(await pipe.execute())
            if size > _MAX_COMPACTION_INPUT_BYTES:
                return None
        return await self._read_hot(key)

    async def _read_archive_attachment(self, key, identity):
        value = await self._redis.hget(key, identity)
        if value is None:
            raise RuntimeError(f"Redis attachment {identity!r} disappeared during archival")
        return await asyncio.to_thread(base64.b64decode, value)

    async def _ack_archive_snapshot(self, sid, fields):
        from redis.exceptions import WatchError

        key = self._session_key(sid)
        deleted = fields.get("deleted") == "1"
        try:
            async with self._redis.pipeline() as pipe:
                await cast("RedisSessionCoordination", self)._owned(pipe)
                await pipe.watch(key)
                revision, current_deleted, quiescent, base_snapshot, base_archive, base_revision = await pipe.hmget(
                    key, ("revision", "deleted", "quiescent", "base_snapshot", "base_archive", "base_revision")
                )
                if revision != fields.get("revision") or current_deleted != fields.get(
                    "deleted"
                ) or (base_snapshot, base_archive, base_revision) != (
                    fields.get("base_snapshot"), fields.get("base_archive"), fields.get("base_revision"),
                ):
                    return
                if "commit_id" in fields and await pipe.hget(key, "commit_id") != fields["commit_id"]:
                    return False
                token = base_snapshot
                parent = await pipe.hget(self._key("parents"), sid) if deleted else None
                replace_baseline = (
                    base_archive is None and base_revision is not None and self._archive_base_writes_enabled()
                )
                pipe.multi()
                pipe.srem(self._key("pending"), sid)
                if deleted:
                    pipe.delete(
                        key,
                        self._key(f"attachments:{sid}"),
                        self._key(f"derived:{sid}"),
                        *metadata_index_keys(self, sid),
                    )
                    if token:
                        pipe.delete(self._key(f"snapshot:{token}"))
                    pipe.hset(key, "deleted", "1")
                    pipe.hdel(self._key("parents"), sid)
                    if parent is not None:
                        pipe.zrem(self._key("child-edges:v2"), parent + "\0" + sid)
                else:
                    pipe.hset(key, mapping={
                        "archived_revision": fields["revision"],
                        "archived_prefix": f'{fields["revision"]}:{fields["last_sequence"]}',
                    })
                    if base_archive is not None or replace_baseline:
                        # Advance the baseline and release acknowledged Redis journal
                        # fields in the same transaction.
                        pipe.hset(key, "base_revision", revision)
                        for start in range(int(base_revision) + 1, int(revision) + 1, 128):
                            stop = min(start + 128, int(revision) + 1)
                            pipe.hdel(key, *(f"d:{number}" for number in range(start, stop)))
                    if replace_baseline:
                        pipe.hset(key, "base_archive", uuid.uuid4().hex)
                        pipe.hdel(key, "base", "base_snapshot", "base_parts")
                        if token is not None:
                            pipe.delete(self._key(f"snapshot:{token}"))
                            token = None
                if deleted or quiescent == "1":
                    pipe.srem(self._key("resident"), sid)
                    pipe.srem(self._key("dispatch_sessions"), sid)
                    if deleted:
                        pipe.srem(self._key("suspended"), sid)
                    if not deleted:
                        cached_keys = [
                            key,
                            self._key(f"attachments:{sid}"),
                            self._key(f"derived:{sid}"),
                            *metadata_index_keys(self, sid),
                        ]
                        if token:
                            cached_keys.append(self._key(f"snapshot:{token}"))
                        for cached in cached_keys:
                            pipe.expire(cached, self.retention_seconds)
                await pipe.execute()
                return True
        except WatchError:
            return False
