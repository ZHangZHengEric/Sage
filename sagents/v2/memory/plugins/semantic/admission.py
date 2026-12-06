"""Freeze structured-memory permissions only for an explicitly selected engine."""
import hashlib
import json

from sagents.v2.contracts.errors import ConflictError, ErrorCategory, RuntimeErrorInfo
from sagents.v2.memory.contracts import MemoryScope
from sagents.v2.memory.engine import MemoryConflict
from sagents.v2.memory.sources import ENGINE_MARKER
from sagents.v2.memory.identity import bind_memory_identity, command_memory_scope
from sagents.v2.memory.plugins._shared.identity import workspace_authority_scope


class SemanticMemoryAdmission:
    def __init__(self, configuration, *, authority=None):
        self.configuration = configuration
        self.authority = authority

    async def __call__(self, command, context, *, parent_command):
        # The execution binding has now resolved the actual child relationship.
        command = bind_memory_identity(command, context, parent_command=parent_command)
        documents = command.config.metadata.get("identity_documents", {})
        if isinstance(documents, dict) and any(str(name).upper() in {"USER","MEMORY"} and content for name,content in documents.items()):
            raise ValueError("structured memory cannot share legacy USER/MEMORY context ownership")
        config = self.configuration
        authority = self.authority
        if parent_command is not None and ENGINE_MARKER in parent_command.config.metadata:
            parent_authority = parent_command.config.metadata[ENGINE_MARKER]
            authority_scope = parent_authority["authority_scope"]
            authority_generation = parent_authority["authority_generation"]
        else:
            scope = workspace_authority_scope(command_memory_scope(command,context))
            authority_scope = scope.model_dump(mode="json")
            authority_generation = None
        behavior = config["agents"].get(command.agent_id)
        if behavior is None:
            behavior = dict(config["agents"][config["entrypoint"]])
            if command.parent_run_id or command.background_of_run_id:
                behavior["auto_write"] = False
        marker = {"plugin": config["plugin"], "manifest_hash":config["manifest_hash"],
                  "agent_id":command.agent_id,"authority_scope":authority_scope, **behavior}
        if authority is not None:
            payload = command.model_dump(mode="json")
            payload["config"]["metadata"].pop(ENGINE_MARKER, None)
            # Compare caller intent and frozen host grants, excluding only generated generation.
            request_hash = hashlib.sha256(json.dumps([payload, marker],sort_keys=True).encode()).hexdigest()
            actor_key = json.dumps([context.actor.tenant_id,context.actor.principal_type.value,context.actor.principal_id])
            try:
                marker = await authority.freeze_admission(actor_key, command.idempotency_key, request_hash, marker,
                    MemoryScope.model_validate(authority_scope), inherited_generation=authority_generation)
            except MemoryConflict as exc:
                raise ConflictError(RuntimeErrorInfo(code="idempotency.conflict",category=ErrorCategory.CONFLICT,
                    message=str(exc),safe_to_resume=False)) from exc
        else:
            marker["authority_generation"] = authority_generation or 0
        command = command.model_copy(update={"config": command.config.model_copy(update={"metadata": {
            **command.config.metadata, ENGINE_MARKER: marker,
        }})})
        return command
