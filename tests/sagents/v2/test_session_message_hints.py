"""Polling does not hydrate SQL history or bypass durable owner checks."""

import json
from datetime import datetime, timezone

import fakeredis.aioredis
import pytest

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.runtime.session.access import AuthorizedSessionAccess
from tests.sagents.v2.test_mysql_session_store_matrix import CONTEXT
from tests.sagents.v2.test_redis_mysql_session_store import Archive, store


async def test_cached_sequences_check_owner_generation_and_missing_heads():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    backend = store(redis, Archive(), key_prefix="hint-test")
    access = AuthorizedSessionAccess(backend)
    try:
        await backend._ensure_ready()
        now = datetime.now(timezone.utc).isoformat()
        for sid in ("valid", "stale"):
            encoded = json.dumps(["commit", CONTEXT.actor.model_dump(mode="json"), {
                "session_id": sid, "revision": 12, "last_sequence": 8000,
                "created_at": now, "updated_at": now,
            }])
            await redis.hset(backend._session_key(sid), mapping={
                "revision": "12", "commit_id": "commit" if sid == "valid" else "old",
                "session_head": encoded,
            })
        assert await access.cached_session_sequences(dict.fromkeys(("valid", "stale", "missing"), CONTEXT)) == {"valid": 8000}
        assert not backend._loaded_session_ids
        other = CONTEXT.model_copy(update={"actor": CONTEXT.actor.model_copy(update={"tenant_id": "other"})})
        with pytest.raises(SageV2Error):
            await access.cached_session_sequences({"valid": other})
    finally:
        await backend.close()
