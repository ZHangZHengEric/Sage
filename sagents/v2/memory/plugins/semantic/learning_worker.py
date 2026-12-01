"""One bounded worker; durable database claims survive its cancellation/restart."""
import asyncio
import json
import logging
import uuid

from sagents.v2.memory.engine import MemoryConflict
from sagents.v2.memory.plugins.semantic.extraction import LEARNING_PROMPT, MemoryDecisions, evidence_payload, validate_decisions

LOGGER = logging.getLogger(__name__)


class MemoryLearningWorker:
    def __init__(self, store, source_feed, model_runner, *, poll_seconds=30, lease_seconds=180,
                 max_source_bytes=64000, max_merge_records=50, algorithm_version=None, recover_deletions=None):
        if poll_seconds <= 0 or lease_seconds <= 0:
            raise ValueError("learning intervals must be positive")
        self.store, self.feed, self.model_runner = store, source_feed, model_runner
        self.poll_seconds, self.lease_seconds = poll_seconds, lease_seconds
        self.max_source_bytes, self.max_merge_records = max_source_bytes, max_merge_records
        self.algorithm_version = algorithm_version
        self.recover_deletions = recover_deletions
        self.owner = uuid.uuid4().hex
        self._wake = asyncio.Event()
        self._task = None
        self._closed = False
        self._cursors = {}
        self.last_error = None

    def start(self):
        self._task = asyncio.create_task(self._loop(), name="sage-memory-learning")

    def wake(self):
        self._wake.set()

    def health(self):
        return {"running": self._task is not None and not self._task.done(), "last_error": self.last_error}

    async def close(self):
        self._closed = True
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self):
        while not self._closed:
            self._wake.clear()
            try:
                if self.recover_deletions is not None:
                    try:
                        await self.recover_deletions()
                    except Exception as exc:
                        self.last_error = type(exc).__name__
                        LOGGER.exception("memory deletion recovery failed")
                roots = await self.feed.targets() if self.feed is not None else ()
                for scope in roots:
                    try:
                        await self.recover_page(scope)
                    except Exception as exc:
                        self.last_error = type(exc).__name__
                        LOGGER.warning("memory source sweep failed", extra={"error_type":type(exc).__name__})
                from sagents.v2.memory.indexing import scope_key
                targets = {scope_key(scope):scope for scope in roots}
                for scope in await self.store.pending_scopes(roots):
                    targets.setdefault(scope_key(scope),scope)
                for scope in targets.values():
                    if await self.process_one(scope):
                        self._wake.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = type(exc).__name__
                LOGGER.exception("memory learning sweep failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass

    async def recover_page(self, scope):
        from sagents.v2.memory.indexing import scope_key
        key = scope_key(scope)
        page = await self.feed.page(scope, cursor=self._cursors.get(key))
        for source in page.sources:
            if self.algorithm_version is not None and source.algorithm_version != self.algorithm_version:
                continue
            target = source.scope or scope
            if source.root_scope is not None and source.root_scope != scope:
                raise PermissionError("source feed returned a different root scope")
            try:
                await self.store.publish_staged(target, source)
            except MemoryConflict:
                self.last_error = "MemoryConflict"
            await self.store.enqueue(target, source)
        self._cursors[key] = page.cursor

    async def process_one(self, scope):
        claim = await self.store.claim(scope, self.owner, lease_seconds=self.lease_seconds, algorithm_version=self.algorithm_version)
        if claim is None:
            return False
        try:
            evidence = await self.feed.read(scope, claim.source)
            rows = evidence_payload(evidence, max_source_bytes=self.max_source_bytes)
            revision, _ = await self.store.scope_version(scope)
            # Chinese/English FTS candidates plus a bounded recent navigation set.
            existing = await self.store.profile_records(scope, limit=self.max_merge_records)
            from sagents.v2.memory.contracts import MemoryQuery
            query = "\n".join(str(row["content"]) for row in rows if row["role"] == "user")[:4000]
            related = await self.store.recall(MemoryQuery(scope=scope, text=query, limit=min(100, self.max_merge_records))) if query else ()
            merged = {hit.record.memory_id: hit.record for hit in related}
            for record in existing:
                if len(merged) >= self.max_merge_records:
                    break
                merged.setdefault(record.memory_id, record)
            existing = tuple(merged.values())
            payload = {"evidence": rows, "existing": [r.context_value() for r in existing]}
            if len(json.dumps(payload, ensure_ascii=False).encode()) > self.max_source_bytes * 2:
                raise ValueError("memory merge input exceeds its budget")
            response = await asyncio.wait_for(self.model_runner(
                claim.source, LEARNING_PROMPT, json.dumps(payload, ensure_ascii=False), MemoryDecisions.model_json_schema()),
                timeout=self.lease_seconds * 0.8)
            mutations = validate_decisions(response, scope=scope, source=claim.source, evidence_rows=rows, existing=existing)
            # Re-authorize after inference, just before the fenced transaction.
            await self.feed.authorize(scope, claim.source)
            await self.store.apply_mutations(scope, mutations, expected_scope_revision=revision,
                                             idempotency_key="learn:" + claim.source.key, claim=claim)
            self.last_error = None
        except asyncio.CancelledError:
            raise  # Leave the durable claim to expire; no false success watermark.
        except PermissionError:
            await self.store.cancel_source(scope, claim.source)
        except Exception as exc:
            self.last_error = type(exc).__name__
            try:
                await self.store.retry(claim, delay_seconds=min(300, 2 ** min(claim.attempts, 8)))
            except MemoryConflict:
                pass  # A newer owner or forget generation has already fenced us.
        return True
