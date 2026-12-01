"""Scope and incarnation identities shared by optional memory plugins."""

import hashlib
import json

from sagents.v2.memory.contracts import MemoryScope
from sagents.v2.memory.identity import MEMORY_ENGINE_KEY, command_memory_scope


def session_memory_namespace(session_id, session_token):
    return "session:" + hashlib.sha256(json.dumps([session_id,session_token]).encode()).hexdigest()


def semantic_command_scope(command, *, session_id=None, session_token=None, scope_mode="agent"):
    scope = command_memory_scope(command)
    if command.config.metadata.get(MEMORY_ENGINE_KEY, {}).get("scope",scope_mode) == "session":
        if not session_id or not session_token:
            raise ValueError("session memory requires the canonical Session ID and creation token")
        scope = scope.model_copy(update={"session_id": session_memory_namespace(session_id,session_token)})
    return scope


def workspace_authority_scope(scope):
    return MemoryScope(tenant_id=scope.tenant_id,principal_id=scope.principal_id,workspace_id=scope.workspace_id)
