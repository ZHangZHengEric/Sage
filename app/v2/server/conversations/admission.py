"""Shared admission for AG-UI and A2A runs."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio

from app.v2.server.catalog.records import (
    UserCatalog,
    enabled_a2a_agents,
    enabled_mcp_servers,
    require_agent,
)
from app.v2.server.conversations.composition import composition_metadata
from app.v2.server.conversations.records import resolve_thread_agent_id
from app.v2.server.skills.records import SkillRecord
from app.v2.server.runtime.policy import ExecutionPolicy, execution_metadata, intersect_policies, server_ceiling
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.runtime.observability.logs import get_logger
from sagents.v2.runtime.observability.timing import log_duration

LOGGER = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class AdmittedRun:
    session_id: str
    agent_id: str
    agent: object
    skills: tuple[SkillRecord, ...]
    catalog: UserCatalog
    metadata: dict
    model_ready: bool
    max_steps: int | None

    @property
    def enabled_skills(self):
        from app.v2.server.skills.runtime import enabled_skill_names
        from sagents.v2.agent.management import AgentPackageBundle
        raw = self.metadata.get("server_v2.composition", {}).get("package")
        package = AgentPackageBundle.model_validate(raw) if raw is not None else self.agent.package_bundle
        return enabled_skill_names(self.skills, package)


class RunAdmission:
    def __init__(self, *, threads, catalog, skills, execution, users=None, settings=None,
                 session_access=None, context_for=None) -> None:
        self.threads = threads
        self.catalog = catalog
        self.skills = skills
        self.execution = execution
        self.users = users
        self.settings = settings
        self.session_access = session_access
        self.context_for = context_for

    async def _read(self, phase, operation, session_id):
        with log_duration(LOGGER, "server.admission.phase", "运行入口准备阶段结束",
                          session_id=session_id, attributes={"phase": phase}):
            return await operation

    async def _verify_unclaimed_session(self, *, binding, tenant_id, user_id,
                                        session_id, agent_id, pin_existing):
        if binding is not None or self.session_access is None or tenant_id is not None:
            return
        assert self.context_for is not None
        context = self.context_for(user_id)
        try:
            runs = await self.session_access.list_session_runs(session_id, context)
        except SageV2Error as exc:
            if not exc.info.code.endswith("not_found"):
                raise
            runs = ()
        for run in runs:
            command = await self.session_access.get_start_command(run.run_id, context)
            if (command.config.metadata.get("server_v2.workspace_user_id", user_id) != user_id
                    or (agent_id and command.agent_id != agent_id and not pin_existing)):
                raise SageV2Error(RuntimeErrorInfo(
                    code="server.session.ownership_conflict", category=ErrorCategory.CONFLICT,
                    message="Session belongs to another tenant or Agent",
                    metadata={"side_effect_state": "not_applied"},
                ))

    async def prepare(
        self,
        *,
        user_id: str,
        session_id: str,
        agent_id: str,
        pin_existing: bool,
        call_depth: int = 0,
        package=None,
        absent: str = "thread not found",
        tenant_id: str | None = None,
        key_id: str | None = None,
    ) -> AdmittedRun:
        existing, binding = await asyncio.gather(
            self._read("thread_read", self.threads.find(session_id), session_id),
            self._read("binding_read", self.threads.binding(session_id), session_id),
        )
        if existing is not None and existing.user_id != user_id:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="server.conversations.admission.not_found",
                    category=ErrorCategory.VALIDATION,
                    message=absent,
                )
            )
        if binding is not None and (
            binding.owner_id != user_id or binding.tenant_id != (tenant_id or user_id)
            or (agent_id and agent_id != binding.agent_id and not pin_existing)
        ):
            raise SageV2Error(RuntimeErrorInfo(
                code="server.session.ownership_conflict", category=ErrorCategory.CONFLICT,
                message="session_id is already bound to another tenant or Agent",
                metadata={"side_effect_state": "not_applied"},
            ))
        requested = (
            resolve_thread_agent_id(existing, agent_id) if pin_existing else agent_id
        )
        catalog, _ = await asyncio.gather(
            self._read("catalog_read", self.catalog.get_for_run(user_id, requested or None)
                       if package is None else self.catalog.editor_catalog(user_id), session_id),
            self._read("session_ownership", self._verify_unclaimed_session(
                binding=binding, tenant_id=tenant_id, user_id=user_id, session_id=session_id,
                agent_id=agent_id, pin_existing=pin_existing), session_id),
        )
        with log_duration(LOGGER, "server.admission.phase", "运行包解析结束",
                          session_id=session_id, attributes={"phase": "package_resolve"}):
            from app.v2.server.catalog.model_config import app_models
            model_config = app_models(catalog)
            if package is None:
                agent = require_agent(catalog, requested or None)
                from app.v2.server.catalog.packages import bind_catalog_members
                agent = agent.model_copy(update={"package": bind_catalog_members(agent, catalog)})
            else:
                from app.v2.server.catalog.records import AgentRecord
                from app.v2.server.catalog.packages import is_external_tool
                package_manifest = package.resolved_manifest()
                from sagents.v2.agent.management.loading import resolve_bundle
                resolve_bundle(package, package_manifest.runtime, models=model_config)
                root_id = package_manifest.entrypoint.agent
                if root_id is None:
                    raise SageV2Error(RuntimeErrorInfo(
                        code="server.package.entrypoint_invalid", category=ErrorCategory.VALIDATION,
                        message="Package 必须指定 Agent 入口；Flow 请配置在 Agent 的 entrypoint 中",
                    ))
                if requested and requested != root_id:
                    raise ValueError("Package entrypoint does not match the session Agent")
                definition = package_manifest.agents[root_id]
                model_id = definition.models.get("primary", "default")
                agent = AgentRecord(id=root_id, name=definition.name,
                    instructions=definition.instructions.inline or "",
                    model_id=model_id if model_id != "default" else "",
                    tools=list(definition.tools), skills=list(definition.skills),
                    external_tools=[name for name in definition.tools if is_external_tool(name)],
                    tool_approval=definition.tool_approval)

            # Freeze the effective package budget with the admitted Agent. The
            # resolver intersects Agent budgets with the package policy ceiling.
            from app.v2.server.config.manifest import server_v2_run_manifest
            effective = package.resolved_manifest() if package else server_v2_run_manifest(
                self.settings, agent=agent, skills=tuple(agent.skills),
                registry=getattr(self.catalog, "extensions", None),
            )
            bundle = package or agent.package_bundle.model_copy(update={"manifest": effective})
            from sagents.v2.agent.management.loading import resolve_bundle, bundle_agent_definitions
            resolved = resolve_bundle(bundle, effective.runtime, models=model_config)
        member_grants = None
        if package is None:
            if bundle.dependencies:
                from app.v2.server.catalog.packages import catalog_execution_grants
                member_grants = catalog_execution_grants(bundle, catalog)

            async def catalog_skills():
                if member_grants is None:
                    return tuple(await self.skills.bound_skills(owner_user_id=user_id, agent_id=agent.id)), None
                ids = tuple(dict.fromkeys(grant["agent_id"] for grant in member_grants.values()))
                records = await asyncio.gather(*(
                    self.skills.bound_skills(owner_user_id=user_id, agent_id=member_id)
                    for member_id in ids
                ))
                by_id = {member_id: tuple(skills) for member_id, skills in zip(ids, records, strict=True)}
                return by_id[agent.id], {
                    alias: by_id[grant["agent_id"]] for alias, grant in member_grants.items()
                }

            skill_read = catalog_skills()
        else:
            async def package_skills():
                records = await self.skills.list_visible(user_id=user_id, role="user")
                definitions = bundle_agent_definitions(bundle)
                snapshots = {
                    alias: tuple(item for item in records if item.name in definition.skills)
                    for alias, definition in definitions.items()
                }
                return snapshots[agent.id], snapshots

            skill_read = package_skills()
        reads = [self._read("skills_read", skill_read, session_id)]
        if self.users is not None:
            reads.append(self._read("user_read", self.users.get_by_id(user_id), session_id))
        (skills, member_skills), *users = await asyncio.gather(*reads)
        user = users[0] if users else None
        if self.users is not None and user is None:
            raise SageV2Error(RuntimeErrorInfo(code="server.admission.forbidden",
                category=ErrorCategory.AUTHORIZATION, message="User no longer exists"))
        policy = intersect_policies(
            user.execution_policy if user else ExecutionPolicy(),
            agent.execution_policy,
            server_ceiling(self.settings) if self.settings else ExecutionPolicy(shell="sandboxed"),
        )
        grant_metadata = execution_metadata(policy, user_id=user_id, agent_id=agent.id, key_id=key_id)
        if self.settings is not None:
            grant_metadata["server_v2.network"] = {
                "requested": agent.sandbox.network,
                "serverCeiling": self.settings.sandbox_network_mode,
            }
        if member_grants is not None:
            from app.v2.server.runtime.policy import EXECUTION_METADATA_KEY
            grant_metadata[EXECUTION_METADATA_KEY]["agents"] = member_grants
        with log_duration(LOGGER, "server.admission.phase", "运行配置快照构建结束",
                          session_id=session_id, attributes={"phase": "metadata_build"}):
            metadata = {"server_v2.models": model_config.model_dump(mode="json"), **composition_metadata(
                agent=agent,
                skills=skills,
                mcp_servers=tuple(item.name for item in enabled_mcp_servers(catalog)),
                a2a_agents=tuple(item.name for item in enabled_a2a_agents(catalog)),
                call_depth=call_depth, package=package, member_skills=member_skills,
            ), **grant_metadata}
        return AdmittedRun(
            session_id=session_id,
            agent_id=agent.id,
            agent=agent,
            skills=skills,
            catalog=catalog,
            metadata=metadata,
            model_ready=self.execution.has_model(catalog),
            max_steps=resolved.policy_ceilings[agent.id].max_steps,
        )
