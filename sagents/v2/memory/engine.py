"""Opt-in structured memory contracts. Legacy providers keep their v2 API."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from pydantic import Field, field_serializer, field_validator, model_validator

from sagents.v2.contracts.common import StrictModel
from sagents.v2.memory.contracts import MemoryRecord, MemoryScope


class MemoryConflict(ValueError):
    """A revision, lease, authorization generation or idempotency mismatch."""


class MemorySource(StrictModel):
    session_id: str
    run_id: str
    publication_id: str
    session_token: str = Field(min_length=1)
    algorithm_version: str = "semantic-v1"
    scope: MemoryScope | None = None
    root_scope: MemoryScope | None = None
    root_session_id: str | None = None
    root_session_token: str | None = None
    authority_generation: int = Field(default=0,ge=0)

    @model_validator(mode="after")
    def root_token_required(self):
        if self.root_session_id not in {None,self.session_id} and not self.root_session_token:
            raise ValueError("a child memory source requires its root Session token")
        return self

    @property
    def key(self) -> str:
        import hashlib
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

    @property
    def origin_key(self) -> str:
        import hashlib
        value = {"session_id": self.session_id, "run_id": self.run_id}
        import json
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class ManagedMemoryRecord(MemoryRecord):
    source: dict[str, Any] = Field(default_factory=dict, exclude=True)
    kind: Literal["preference", "fact", "procedure", "state"] = "fact"
    summary: str = ""
    revision: int = Field(default=1, ge=1)
    status: Literal["active", "superseded", "expired"] = "active"
    sources: tuple[MemorySource, ...] = ()
    expires_at: datetime | None = None
    superseded_by: str | None = None

    def context_value(self):
        value = self.model_dump(mode="json",exclude={"scope","sources"})
        value["sources"] = [source.model_dump(mode="json",include={"session_id","run_id","publication_id"}) for source in self.sources]
        return value

    @field_validator("created_at", "updated_at", "expires_at")
    @classmethod
    def utc_timestamp(cls, value):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("memory timestamps require a timezone")
        return value.astimezone(timezone.utc)

    @field_serializer("created_at", "updated_at", "expires_at", when_used="json")
    def serialize_time(self, value):
        return value.isoformat(timespec="microseconds") if value is not None else None


class MemoryMutation(StrictModel):
    operation: Literal["remember", "revise", "forget"]
    memory_id: str
    expected_revision: int | None = Field(default=None, ge=1)
    record: ManagedMemoryRecord | None = None


class MemoryReceipt(StrictModel):
    status: Literal["committed", "pending_publication"]
    memory_ids: tuple[str, ...]
    scope_revision: int


class LearningClaim(StrictModel):
    scope: MemoryScope
    source: MemorySource
    owner: str
    token: int
    attempts: int
    lease_until: float
    generation: int


class ManagedMemoryStore(Protocol):
    supports_managed_mutations: bool
    async def scope_version(self, scope: MemoryScope) -> tuple[int, int]: ...
    async def authority_generation(self, scope: MemoryScope) -> int: ...
    async def freeze_admission(self, actor_key, intent_key, request_hash, marker, authority_scope, *, inherited_generation=None) -> dict: ...
    async def cancel_session(self, session_id: str, *, session_token: str, recovery_namespace=None, session=None) -> str: ...
    async def resume_session(self, session_id: str, *, session_token: str, deletion_token: str) -> None: ...
    async def purge_session(self, session_id: str, *, session_token: str) -> None: ...
    async def pending_deletions(self, namespace, *, after=None, limit=100): ...
    async def mark_deletion_rollback(self, namespace, tokens) -> None: ...
    async def apply_mutations(self, scope: MemoryScope, mutations: tuple[MemoryMutation, ...], *,
                              expected_scope_revision: int, idempotency_key: str,
                              claim: LearningClaim | None = None) -> MemoryReceipt: ...
    async def stage(self, scope: MemoryScope, source: MemorySource, mutation: MemoryMutation, *,
                    idempotency_key: str) -> MemoryReceipt: ...
    async def publish_staged(self, scope: MemoryScope, source: MemorySource) -> None: ...
    async def enqueue(self, scope: MemoryScope, source: MemorySource) -> None: ...
    async def claim(self, scope: MemoryScope, owner: str, *, lease_seconds: float) -> LearningClaim | None: ...
    async def renew(self, claim: LearningClaim, *, lease_seconds: float) -> LearningClaim: ...
    async def retry(self, claim: LearningClaim, *, delay_seconds: float) -> None: ...
    async def cancel_source(self, scope: MemoryScope, source: MemorySource) -> None: ...
    async def profile_records(self, scope: MemoryScope, *, limit: int) -> tuple[ManagedMemoryRecord, ...]: ...


class MemoryEngine(Protocol):
    async def remember(self, scope: MemoryScope, content: str, **kwargs) -> MemoryReceipt: ...
    async def revise(self, scope: MemoryScope, memory_id: str, expected_revision: int, content: str, **kwargs) -> MemoryReceipt: ...
    async def forget(self, scope: MemoryScope, memory_id: str, expected_revision: int, **kwargs) -> MemoryReceipt: ...
    async def recall(self, query): ...
    async def get(self, scope: MemoryScope, memory_id: str): ...
    async def profile(self, scope: MemoryScope, *, max_chars: int): ...
    async def on_committed(self, scope: MemoryScope, source: MemorySource) -> None: ...
    async def close(self) -> None: ...
    async def health(self) -> dict: ...
