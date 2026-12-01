"""Opt-in structured memory. Publication and scope authority remain with hosts."""
from __future__ import annotations

import hashlib
import json

from sagents.v2.contracts.common import utc_now
from sagents.v2.memory.engine import ManagedMemoryRecord, MemoryConflict, MemoryMutation


def validate_managed_provider(store):
    if getattr(store, "supports_managed_mutations", False) is not True:
        raise ValueError("semantic engine requires a managed-mutations memory provider")
    from sagents.v2.runtime.extensions.capability_contracts import missing_provider_members
    missing = missing_provider_members("memory.provider", store, features=("memory.managed-mutations",))
    if missing:
        raise ValueError("semantic engine requires complete managed-mutations: " + ", ".join(missing))


class SemanticMemoryEngine:
    plugin_id = "sage.memory.engine.semantic"
    name = "Semantic memory engine"
    description = "Versioned explicit memory operations and publication-driven durable learning."

    def __init__(self, store, *, profile_max_chars=4096, max_content_chars=16000):
        validate_managed_provider(store)
        self.store = store
        self.profile_max_chars = profile_max_chars
        self.max_content_chars = max_content_chars
        self.worker = None

    def _content(self, content):
        if not content.strip() or len(content) > self.max_content_chars:
            raise ValueError("memory content is empty or exceeds its content budget")
        return content.strip()

    def _intent(self, operation, memory_id, source, **values):
        payload = {"operation": operation, "memory_id": memory_id, "source": source.model_dump(mode="json"), **values}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    async def _apply(self, scope, mutation, *, idempotency_key, source, pending, intent_hash):
        if not idempotency_key or source is None:
            raise ValueError("explicit memory requires a trusted source and stable tool intent")
        if pending:
            return await self.store.stage(scope, source, mutation, idempotency_key=idempotency_key, intent_hash=intent_hash)
        revision, _ = await self.store.scope_version(scope)
        return await self.store.apply_mutations(scope, (mutation,), expected_scope_revision=revision,
                                               idempotency_key=idempotency_key, intent_hash=intent_hash,source=source)

    async def remember(self, scope, content, *, kind="fact", idempotency_key, source, pending=False, expires_at=None):
        memory_id = "memory_" + hashlib.sha256(idempotency_key.encode()).hexdigest()
        content = self._content(content)
        intent = self._intent("remember", memory_id, source, content=content, kind=kind,
                              expires_at=expires_at.isoformat() if expires_at else None)
        if receipt := await self.store.operation_receipt(scope,idempotency_key,intent,memory_id):
            return receipt
        now = utc_now()
        record = ManagedMemoryRecord(memory_id=memory_id, scope=scope, content=content, kind=kind,
                                     sources=(source,),
                                     expires_at=expires_at, created_at=now, updated_at=now)
        return await self._apply(scope, MemoryMutation(operation="remember", memory_id=memory_id, record=record),
                                 idempotency_key=idempotency_key, source=source, pending=pending, intent_hash=intent)

    async def revise(self, scope, memory_id, expected_revision, content, *, idempotency_key, source, pending=False):
        content = self._content(content)
        intent = self._intent("revise", memory_id, source, expected_revision=expected_revision, content=content)
        if receipt := await self.store.operation_receipt(scope,idempotency_key,intent,memory_id):
            return receipt
        record = await self.get(scope, memory_id)
        if record is None or record.revision != expected_revision:
            raise MemoryConflict("memory revision changed or record is unavailable")
        record = record.model_copy(update={"content": content, "summary": "", "updated_at": utc_now(),
                                          "sources": record.sources if source in record.sources else (*record.sources, source)})
        return await self._apply(scope, MemoryMutation(operation="revise", memory_id=memory_id, expected_revision=expected_revision, record=record),
                                 idempotency_key=idempotency_key, source=source, pending=pending, intent_hash=intent)

    async def forget(self, scope, memory_id, expected_revision, *, idempotency_key, source, pending=False):
        intent = self._intent("forget", memory_id, source, expected_revision=expected_revision)
        if receipt := await self.store.operation_receipt(scope,idempotency_key,intent,memory_id):
            return receipt
        return await self._apply(scope, MemoryMutation(operation="forget", memory_id=memory_id, expected_revision=expected_revision),
                                 idempotency_key=idempotency_key, source=source, pending=pending, intent_hash=intent)

    async def recall(self, query):
        return await self.store.recall(query)

    async def receipt_for_operation(self, scope, operation, *, idempotency_key, source, **arguments):
        if operation == "remember":
            memory_id = "memory_" + hashlib.sha256(idempotency_key.encode()).hexdigest()
            intent = self._intent(operation, memory_id, source, content=self._content(arguments["content"]),
                                  kind=arguments.get("kind", "fact"), expires_at=None)
        else:
            memory_id = arguments["memory_id"]
            values = {"expected_revision":arguments["expected_revision"]}
            if operation == "revise":
                values["content"] = self._content(arguments["content"])
            intent = self._intent(operation, memory_id, source, **values)
        return await self.store.operation_receipt(scope,idempotency_key,intent,memory_id)

    async def get(self, scope, memory_id):
        return await self.store.get(memory_id, scope=scope)

    async def profile(self, scope, *, max_chars=None):
        budget = min(max_chars or self.profile_max_chars, self.profile_max_chars)
        # Retry if a concurrent forget/edit invalidates this request's projection.
        for _ in range(3):
            revision, _ = await self.store.scope_version(scope)
            records = await self.store.profile_records(scope, limit=100)
            lines, included, entries = [], [], []
            size = 0
            for record in records:
                line = f"[{record.memory_id}@{record.revision}] {record.summary or record.content}"
                navigation = False
                if size + len(line) + 1 > budget:
                    line = f"[{record.memory_id}@{record.revision}] {record.kind}; read details with get_memory."
                    navigation = True
                    if size + len(line) + 1 > budget:
                        continue
                lines.append(line)
                included.append((record.memory_id, record.revision))
                entries.append({"identity": (record.memory_id, record.revision), "content": line, "navigation":navigation})
                size += len(line) + 1
            if (await self.store.scope_version(scope))[0] == revision:
                return {"scope_revision": revision, "content": "\n".join(lines), "records": tuple(included), "entries": tuple(entries)}
        raise MemoryConflict("memory profile changed during projection")

    async def on_committed(self, scope, source):
        try:
            await self.store.publish_staged(scope, source)
        except MemoryConflict:
            import logging
            logging.getLogger(__name__).warning("pending memory publication conflicted", extra={"run_id": source.run_id})
        await self.store.enqueue(scope, source)
        if self.worker is not None:
            self.worker.wake()

    def configure_learning(self, source_feed, model_runner, **config):
        from sagents.v2.memory.plugins.semantic.learning_worker import MemoryLearningWorker
        if self.worker is not None:
            raise ValueError("learning worker is already configured")
        self.worker = MemoryLearningWorker(self.store, source_feed, model_runner, **config)
        self.worker.start()

    async def close(self):
        if self.worker is not None:
            await self.worker.close()

    async def health(self):
        return {**await self.store.health(), "learning": self.worker.health() if self.worker else "disabled"}
