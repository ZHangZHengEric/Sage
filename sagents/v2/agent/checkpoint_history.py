"""Content-addressed history windows owned by a Session."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from hashlib import sha256

from pydantic import TypeAdapter, ValidationError

from sagents.v2.agent.state import AgentLoopCheckpointCodec
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.model.contracts import ModelMessage

_MESSAGES = TypeAdapter(tuple[ModelMessage, ...])
_MEDIA_TYPE = "application/vnd.sage.checkpoint-history+json"
_PREFIX = "checkpoint-history-sha256-"
_REFERENCE_KEY = "storage_history_base_ref"


class CheckpointHistory:
    def __init__(self, store, *, write_references: bool):
        self.store = store
        self.write_references = write_references
        self._written: OrderedDict[tuple[str, str], None] = OrderedDict()

    async def encode(self, session_id, state, context, *, ledger_digest):
        if not self.write_references or state.storage_history_base is None:
            return AgentLoopCheckpointCodec.encode(state, ledger_digest=ledger_digest)
        body = await asyncio.to_thread(_MESSAGES.dump_json, state.storage_history_base)
        digest = sha256(body).hexdigest()
        artifact_id = _PREFIX + digest
        key = (session_id, artifact_id)
        if key not in self._written:
            async def content():
                yield body

            # Publish the immutable body before a checkpoint can reference it.
            # Retrying the same write after a restart is idempotent.
            await self.store.put_attachment(
                session_id, artifact_id=artifact_id, media_type=_MEDIA_TYPE,
                content=content(), context=context,
            )
            self._written[key] = None
        self._written.move_to_end(key)
        if len(self._written) > 128:
            self._written.popitem(last=False)
        payload = AgentLoopCheckpointCodec.encode(
            state, ledger_digest=ledger_digest, include_history_base=False,
        )
        payload[_REFERENCE_KEY] = digest
        return payload

    async def decode(self, checkpoint, context):
        state = checkpoint.state
        if _REFERENCE_KEY not in state:
            return AgentLoopCheckpointCodec.decode(state)
        digest = state[_REFERENCE_KEY]
        if (
            not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or "storage_history_base" in state
        ):
            raise self._corrupt("Checkpoint contains an invalid history reference")
        reference, stream = await self.store.get_attachment(
            checkpoint.session_id, _PREFIX + digest, context=context,
        )
        payload = b"".join([chunk async for chunk in stream])
        if (reference.media_type != _MEDIA_TYPE or len(payload) != reference.size_bytes
                or sha256(payload).hexdigest() != digest):
            raise self._corrupt("Checkpoint history does not match its reference")
        try:
            base = await asyncio.to_thread(_MESSAGES.validate_json, payload)
        except ValidationError as exc:
            raise self._corrupt("Checkpoint history has an invalid message format") from exc
        return AgentLoopCheckpointCodec.decode(
            {key: val for key, val in state.items() if key != _REFERENCE_KEY}
        ).model_copy(update={"storage_history_base": base})

    @staticmethod
    def _corrupt(message):
        return SageV2Error(RuntimeErrorInfo(
            code="loop.checkpoint_history_invalid", category=ErrorCategory.CORRUPT_STATE,
            message=message, safe_to_resume=False,
        ))
