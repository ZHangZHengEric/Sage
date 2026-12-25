"""Agent-owned, credential-scoped choices for the root loop of one Run."""
from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error

PROFILE_KEY = "server_v2.run_profile"
ProfileName = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")]


def profile_error(detail, message, category=ErrorCategory.VALIDATION):
    return SageV2Error(RuntimeErrorInfo(
        code="server." + detail, category=category, message=message,
        metadata={"detail": detail, "side_effect_state": "not_applied"},
    ))


class RunProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["simple", "fibre"]
    background_delegation: StrictBool = False
    enabled: StrictBool = True
    allowed_key_ids: tuple[Annotated[str, Field(pattern=r"^akey_[A-Za-z0-9_-]{1,120}$")], ...] = ()

    @model_validator(mode="after")
    def validate_mode(self):
        if self.mode == "simple" and self.background_delegation:
            raise profile_error("agent_profile_incompatible", "Simple cannot delegate background work")
        return self

    @property
    def version(self) -> str:
        data = self.model_dump(mode="json")
        data["allowed_key_ids"] = sorted(set(self.allowed_key_ids))
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


RunProfiles = Annotated[dict[ProfileName, RunProfile], Field(max_length=64)]


def validate_entrypoint(definition):
    entry = definition.entrypoint
    if entry.type != "loop" or entry.loop != "react":
        raise profile_error("agent_profile_incompatible", "Run profiles require a ReAct loop entrypoint")


def freeze_profile(command, agent, name, key_id):
    """Change only the Run's serialized composition. Never publish a catalog edit."""
    root = agent.package_bundle.manifest.agents[agent.id]
    metadata = dict(command.config.metadata)
    profile = None
    if name is not None:
        profile = agent.run_profiles.get(name)
        if profile is None:
            raise profile_error("agent_profile_not_found", "Unknown Agent profile")
        if key_id not in profile.allowed_key_ids:
            raise profile_error("agent_profile_forbidden", "Credential cannot select this profile",
                                ErrorCategory.AUTHORIZATION)
        if not profile.enabled:
            raise profile_error("agent_profile_disabled", "Agent profile disabled", ErrorCategory.CONFLICT)
        validate_entrypoint(root)
        from app.v2.server.conversations.composition import RUN_COMPOSITION_METADATA_KEY

        bundle = agent.package_bundle
        effective = root.model_copy(update={
            "mode": profile.mode, "background_delegation": profile.background_delegation,
        })
        manifest = bundle.manifest.model_copy(update={"agents": {**bundle.manifest.agents, agent.id: effective}})
        selected = agent.model_copy(update={"package": bundle.model_copy(update={"manifest": manifest})})
        metadata[RUN_COMPOSITION_METADATA_KEY] = {
            **metadata[RUN_COMPOSITION_METADATA_KEY],
            "agent": selected.model_dump(mode="json", exclude={"run_profiles"}),
        }
    metadata[PROFILE_KEY] = {
        "name": name, "version": profile.version if profile else None,
        "mode": profile.mode if profile else root.mode,
        "background_delegation": profile.background_delegation if profile else root.background_delegation,
    }
    return command.model_copy(update={"config": command.config.model_copy(update={"metadata": metadata})})
