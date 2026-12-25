from __future__ import annotations

from typing import Protocol
from datetime import datetime, timezone

from app.v2.server.database import Database
from app.v2.server.runtime.policy import ExecutionPolicy

from sqlalchemy import delete, select, text, update

from app.v2.server.catalog.orm import AgentRow, CatalogRow
from app.v2.server.catalog.packages import is_external_tool, package_owner
from app.v2.server.packages.repository import DatabasePackageStore
from app.v2.server.packages.orm import ManagedRecordRow
from sagents.v2.agent.management import AgentPackageBundle
from app.v2.server.identity.orm import UserRow
from app.v2.server.identity.orm import ApiKeyRow
from app.v2.server.skills.orm import AgentSkillSelectionRow
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from app.v2.server.catalog.records import (
    AgentRecord,
    ModelRecord,
    McpServerRecord,
    A2AAgentRecord,
    UserCatalog,
    apply_delete,
    apply_upsert,
    catalog_payload,
    empty_catalog,
)

def require_current_package(actual: str | None, expected: str | None) -> None:
    if expected is not None and actual != expected:
        raise SageV2Error(RuntimeErrorInfo(
            code="server.catalog.package_conflict", category=ErrorCategory.CONFLICT,
            message="Agent configuration changed. Reload before saving.",
        ))


def require_current_profiles(row, expected):
    if expected is not None and (row.run_profiles or {}) != expected:
        from app.v2.server.catalog.run_profiles import profile_error
        raise profile_error("agent_profile_version_conflict", "Reload the current profile versions",
                            ErrorCategory.CONFLICT)


class CatalogStore(Protocol):
    async def get_for_run(self, user_id: str, agent_id: str | None = None) -> UserCatalog: ...
    async def get_execution_policy(self, user_id: str, agent_id: str) -> ExecutionPolicy | None: ...
    async def get_agent(self, user_id: str, agent_id: str) -> AgentRecord: ...
    async def editor_catalog(self, user_id: str) -> UserCatalog: ...
    async def list_resources(
        self, user_ids: list[str], section: str
    ) -> list[tuple[str, ModelRecord | McpServerRecord | A2AAgentRecord]]: ...
    async def list_agent_summaries(self, user_ids: list[str]) -> list[dict]: ...
    async def agent_owner(self, agent_id: str) -> str | None: ...
    async def get(self, user_id: str) -> UserCatalog: ...
    async def create_agent(self, user_id: str, record: AgentRecord) -> None: ...
    async def update_agent(self, user_id: str, record: AgentRecord) -> None: ...
    async def compare_and_swap_package(self, user_id: str, agent_id: str, package: AgentPackageBundle, expected_ref: str) -> None: ...
    async def delete_agent(self, user_id: str, agent_id: str) -> None: ...
    async def replace_models(
        self, user_id: str, catalog: UserCatalog
    ) -> UserCatalog: ...
    async def save_resource(self, user_id: str, section: str, record: McpServerRecord | A2AAgentRecord) -> None: ...
    async def delete_resource(self, user_id: str, section: str, name: str) -> None: ...
    async def list_all_models(
        self, user_ids: list[str]
    ) -> list[tuple[str, ModelRecord]]: ...
    async def default_model(self, user_id: str) -> ModelRecord | None: ...
    async def upsert_model(
        self, user_id: str, payload: dict[str, object]
    ) -> ModelRecord: ...
    async def delete_model(self, user_id: str, model_id: str) -> None: ...


class DatabaseCatalogStore:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.packages = DatabasePackageStore(database)

    async def get_execution_policy(self, user_id: str, agent_id: str) -> ExecutionPolicy | None:
        """Read live authorization without loading packages or locking the catalog."""
        async with self.database.session() as session:
            value = await session.scalar(select(AgentRow.execution_policy).where(
                AgentRow.id == agent_id, AgentRow.owner_user_id == user_id,
            ))
        return ExecutionPolicy.model_validate(value) if value is not None else None

    async def get_agent(self, user_id: str, agent_id: str) -> AgentRecord:
        async with self.database.session() as session:
            row = await session.scalar(select(AgentRow).where(
                AgentRow.id == agent_id, AgentRow.owner_user_id == user_id,
            ))
            if row is None:
                raise _not_found("agent not found")
            stored = await session.scalar(select(ManagedRecordRow).where(
                ManagedRecordRow.owner == package_owner(user_id),
                ManagedRecordRow.kind == "bundle", ManagedRecordRow.ref == row.package_ref,
            ))
        if stored is None:
            raise ValueError("catalog Agent package is missing")
        package = AgentPackageBundle.model_validate(stored.payload)
        if package.content_hash != row.package_ref:
            raise ValueError("catalog Agent package hash mismatch")
        return _agent_record(row, package=package)

    async def editor_catalog(self, user_id: str) -> UserCatalog:
        async with self.database.session() as session:
            row = (await session.execute(select(
                CatalogRow.models, CatalogRow.mcp_servers, CatalogRow.a2a_agents,
            ).where(CatalogRow.user_id == user_id))).first()
        return UserCatalog(**row._mapping) if row else UserCatalog()

    async def get_for_run(self, user_id: str, agent_id: str | None = None) -> UserCatalog:
        """Read one admitted Agent graph, without catalog write locks or unrelated packages."""
        async with self.database.session() as session:
            row = await session.get(CatalogRow, user_id)
            if row is not None:
                records = {}
                pending = {agent_id or row.default_agent_id}
                visited = set()
                while pending:
                    visited.update(pending)
                    values = (await session.execute(
                        select(AgentRow, ManagedRecordRow).outerjoin(ManagedRecordRow,
                            (ManagedRecordRow.owner == package_owner(user_id))
                            & (ManagedRecordRow.kind == "bundle")
                            & (ManagedRecordRow.ref == AgentRow.package_ref))
                        .where(AgentRow.owner_user_id == user_id, AgentRow.id.in_(pending))
                        .order_by(AgentRow.id)
                    )).all()
                    pending = set()
                    for agent, stored in values:
                        if stored is None:
                            raise ValueError("catalog Agent package is missing")
                        package = AgentPackageBundle.model_validate(stored.payload)
                        if package.content_hash != agent.package_ref:
                            raise ValueError("catalog Agent package hash mismatch")
                        record = _agent_record(agent, package=package)
                        records[record.id] = record
                        pending.update(set(record.available_sub_agent_ids) - visited)
                catalog = UserCatalog(default_agent_id=row.default_agent_id,
                    agents=list(records.values()), models=row.models,
                    mcp_servers=row.mcp_servers, a2a_agents=row.a2a_agents)
                # Resolve the root here; missing/cross-owner members are rejected
                # by bind_catalog_members against this same scoped snapshot.
                from app.v2.server.catalog.records import require_agent
                require_agent(catalog, agent_id)
                return catalog
        # Initialization is the only path that needs the existing write lock.
        await self.database.run_transaction(lambda session: self._catalog(session, user_id))
        return await self.get_for_run(user_id, agent_id)

    async def list_agent_summaries(self, user_ids: list[str]) -> list[dict]:
        if not user_ids:
            return []
        catalog_statement = select(
            CatalogRow.user_id, CatalogRow.default_agent_id, CatalogRow.models,
        ).where(CatalogRow.user_id.in_(user_ids))
        async with self.database.session() as session:
            catalogs = (await session.execute(catalog_statement)).all()
        initialized = {row.user_id for row in catalogs}
        missing = [user_id for user_id in user_ids if user_id not in initialized]
        # Preserve lazy creation of the user's default agent, without loading
        # packages or taking write locks for already initialized catalogs.
        for user_id in missing:
            async with self.database.transaction() as session:
                await self._catalog(session, user_id)
        statement = select(
            AgentRow.id, AgentRow.owner_user_id, AgentRow.package_ref,
        ).where(AgentRow.owner_user_id.in_(user_ids)).order_by(AgentRow.id)
        async with self.database.session() as session:
            if missing:
                catalogs = (await session.execute(catalog_statement)).all()
            rows = (await session.execute(statement)).all()
        owners = {user_id: package_owner(user_id) for user_id in user_ids}
        async with self.database.session() as session:
            refs = {row.package_ref for row in rows}
            packages = (await session.execute(select(
                ManagedRecordRow.owner, ManagedRecordRow.ref,
                ManagedRecordRow.payload["manifest"]["agents"].label("definitions"),
            ).where(
                ManagedRecordRow.owner.in_(owners.values()),
                ManagedRecordRow.kind == "bundle", ManagedRecordRow.ref.in_(refs),
            ))).all() if refs else []
        definitions = {(row.owner, row.ref): row.definitions for row in packages}
        models = {row.user_id: {model["id"]: model["model"] for model in row.models}
                  for row in catalogs}
        defaults = {row.user_id: row.default_agent_id for row in catalogs}
        owner_order = {user_id: index for index, user_id in enumerate(user_ids)}
        result = []
        for row in sorted(rows, key=lambda row: (
            owner_order[row.owner_user_id], row.id != defaults[row.owner_user_id], row.id,
        )):
            agents = definitions.get((owners[row.owner_user_id], row.package_ref))
            if agents is None or row.id not in agents:
                raise ValueError("catalog Agent package is missing")
            agent = agents[row.id]
            model_id = agent.get("models", {}).get("primary", "default")
            model_id = "" if model_id == "default" else model_id
            result.append(dict(
                id=row.id, user_id=row.owner_user_id, name=agent["name"],
                description=agent.get("description") or "", model_id=model_id,
                model_name=models[row.owner_user_id].get(model_id, model_id),
                tool_count=sum(not is_external_tool(name) for name in agent.get("tools", [])),
                skill_count=len(agent.get("skills", [])),
            ))
        return result

    async def agent_owner(self, agent_id: str) -> str | None:
        async with self.database.session() as session:
            return await session.scalar(
                select(AgentRow.owner_user_id).where(AgentRow.id == agent_id)
            )

    async def _catalog(self, session, user_id: str) -> CatalogRow:
        # Lock a stable parent even before the first catalog is created. This
        # serializes initialization/default changes across server processes.
        owner = await session.get(UserRow, user_id, with_for_update=True)
        if owner is None:
            raise _not_found("user not found")
        row = await session.get(CatalogRow, user_id, with_for_update=True)
        if row is None:
            initial = empty_catalog()
            initial_record = initial.agents[0]
            session.add(await self._new_agent_row(session, user_id, initial_record))
            row = CatalogRow(
                user_id=user_id,
                default_agent_id=initial.default_agent_id,
                models=[],
                mcp_servers=[],
                a2a_agents=[],
            )
            session.add(row)
            await session.flush()
        return row

    async def get(self, user_id: str) -> UserCatalog:
        async with self.database.transaction() as session:
            row = await self._catalog(session, user_id)
            agents = (
                await session.scalars(
                    select(AgentRow)
                    .where(AgentRow.owner_user_id == user_id)
                    .order_by(AgentRow.id)
                )
            ).all()
            if any(not agent.package_ref for agent in agents):
                raise ValueError("catalog Agent package is missing")
            refs = {agent.package_ref for agent in agents}
            package_rows = (await session.scalars(select(ManagedRecordRow).where(
                ManagedRecordRow.owner == package_owner(user_id),
                ManagedRecordRow.kind == "bundle", ManagedRecordRow.ref.in_(refs),
            ))).all() if refs else []
            packages = {row.ref: row for row in package_rows}
            records = []
            for agent in agents:
                stored = packages.get(agent.package_ref)
                if stored is None:
                    raise ValueError("catalog Agent package is missing")
                package = AgentPackageBundle.model_validate(stored.payload)
                if package.content_hash != agent.package_ref:
                    raise ValueError("catalog Agent package hash mismatch")
                records.append(_agent_record(agent, package=package))
            records.sort(key=lambda agent: agent.id != row.default_agent_id)
            return UserCatalog(
                default_agent_id=row.default_agent_id,
                agents=records,
                models=row.models,
                mcp_servers=row.mcp_servers,
                a2a_agents=row.a2a_agents,
            )

    async def create_agent(self, user_id: str, record: AgentRecord) -> None:
        async with self.database.transaction() as session:
            await self._catalog(session, user_id)
            session.add(await self._new_agent_row(session, user_id, record))

    async def update_agent(
        self, user_id: str, record: AgentRecord, *, expected_package_ref: str | None = None,
        expected_profiles: dict | None = None,
    ) -> None:
        record = AgentRecord.model_validate(record.model_dump(mode="json"))
        async with self.database.transaction() as session:
            if expected_package_ref is not None and session.get_bind().dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            await self._catalog(session, user_id)
            row = await session.get(AgentRow, record.id, with_for_update=True)
            if row is None or row.owner_user_id != user_id:
                raise _not_found("agent not found")
            require_current_package(row.package_ref, expected_package_ref)
            require_current_profiles(row, expected_profiles)
            row.package_ref = await self.packages.save_in_transaction(session, package_owner(user_id), record.package)
            for key, value in _agent_values(record).items():
                setattr(row, key, value)

    async def compare_and_swap_package(self, user_id, agent_id, package, expected_ref):
        """Apply a candidate and its Skill selection changes in one transaction."""
        async with self.database.transaction() as session:
            if session.get_bind().dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            row = await session.get(AgentRow, agent_id, with_for_update=True)
            if row is None or row.owner_user_id != user_id:
                raise _not_found("agent not found")
            if row.package_ref != expected_ref:
                raise ValueError("Agent package conflict; reload before applying the candidate")
            current = AgentRecord(id=agent_id, name=package.manifest.agents[agent_id].name,
                                  package=package, execution_policy=ExecutionPolicy.model_validate(row.execution_policy),
                                  run_profiles=row.run_profiles or {})
            if current.run_profiles:
                from app.v2.server.catalog.run_profiles import validate_entrypoint
                validate_entrypoint(package.manifest.agents[agent_id])
            row.package_ref = await self.packages.save_in_transaction(session, package_owner(user_id), package)
            for key, value in _agent_values(current).items():
                setattr(row, key, value)
            await session.execute(delete(AgentSkillSelectionRow).where(
                AgentSkillSelectionRow.owner_user_id == user_id, AgentSkillSelectionRow.agent_id == agent_id,
                AgentSkillSelectionRow.skill_name.not_in(current.skills)))

    async def _new_agent_row(self, session, user_id, record):
        record = AgentRecord.model_validate(record.model_dump(mode="json"))
        row = _agent_row(user_id, record)
        row.package_ref = await self.packages.save_in_transaction(session, package_owner(user_id), record.package)
        return row


    async def delete_agent(self, user_id: str, agent_id: str) -> None:
        async with self.database.transaction() as session:
            catalog = await self._catalog(session, user_id)
            row = await session.get(AgentRow, agent_id, with_for_update=True)
            if row is None or row.owner_user_id != user_id:
                raise _not_found("agent not found")
            remaining = (
                await session.scalars(
                    select(AgentRow.id)
                    .where(AgentRow.owner_user_id == user_id, AgentRow.id != agent_id)
                    .order_by(AgentRow.id)
                )
            ).all()
            if not remaining:
                raise _not_found("at least one agent is required")
            if catalog.default_agent_id == agent_id:
                catalog.default_agent_id = remaining[0]
            await session.execute(
                delete(AgentSkillSelectionRow).where(
                    AgentSkillSelectionRow.owner_user_id == user_id,
                    AgentSkillSelectionRow.agent_id == agent_id,
                )
            )
            # A deleted agent's credentials must never become unscoped keys.
            await session.execute(
                update(ApiKeyRow)
                .where(
                    ApiKeyRow.owner_user_id == user_id,
                    ApiKeyRow.agent_id == agent_id,
                    ApiKeyRow.revoked_at == "",
                )
                .values(revoked_at=datetime.now(timezone.utc).isoformat())
            )
            await session.delete(row)

    async def replace_models(
        self, user_id: str, catalog: UserCatalog
    ) -> UserCatalog:
        documents = catalog_payload(catalog)
        async with self.database.transaction() as session:
            row = await self._catalog(session, user_id)
            row.models = documents["models"]
        return catalog

    async def save_resource(self, user_id, section, record):
        document = record.model_dump(mode="json")
        document["api_key"] = record.api_key.get_secret_value() if record.api_key is not None else None
        await self._write_resource(user_id, section, record.name, document)

    async def delete_resource(self, user_id, section, name):
        await self._write_resource(user_id, section, name, None)

    async def _write_resource(self, user_id, section, name, document):
        if section not in {"mcp_servers", "a2a_agents"}:
            raise ValueError(f"unknown resource section: {section}")
        # Runtime catalog projections may omit unusable records. Mutate only
        # the named raw document, never write that filtered projection back.
        async with self.database.transaction() as session:
            row = await self._catalog(session, user_id)
            original = getattr(row, section)
            updated = []
            found = False
            for item in original:
                if isinstance(item, dict) and item.get("name") == name:
                    found = True
                    if document is not None:
                        updated.append(document)
                else:
                    updated.append(item)
            if not found and document is not None:
                updated.append(document)
            setattr(row, section, updated)

    async def list_all_models(
        self, user_ids: list[str]
    ) -> list[tuple[str, ModelRecord]]:
        return await self.list_resources(user_ids, "models")

    async def list_resources(self, user_ids: list[str], section: str):
        # Resource lists never need Agent packages, bindings, or catalog write locks.
        record_type = {
            "models": ModelRecord,
            "mcp_servers": McpServerRecord,
            "a2a_agents": A2AAgentRecord,
        }[section]
        if not user_ids:
            return []
        column = getattr(CatalogRow, section)
        async with self.database.session() as session:
            rows = (await session.execute(select(
                CatalogRow.user_id, column,
            ).where(CatalogRow.user_id.in_(user_ids)))).all()
        documents = {user_id: items for user_id, items in rows}
        return [
            (user_id, record_type.model_validate(item))
            for user_id in user_ids
            for item in documents.get(user_id, [])
        ]

    async def default_model(self, user_id: str) -> ModelRecord | None:
        models = (await self.get(user_id)).models
        return next(
            (item for item in models if item.is_default), models[0] if models else None
        )

    async def upsert_model(
        self, user_id: str, payload: dict[str, object]
    ) -> ModelRecord:
        record, catalog = apply_upsert(await self.get(user_id), payload)
        await self.replace_models(user_id, catalog)
        return record

    async def delete_model(self, user_id: str, model_id: str) -> None:
        catalog = apply_delete(await self.get(user_id), model_id)
        await self.replace_models(user_id, catalog)


def _agent_values(record: AgentRecord) -> dict:
    return record.model_dump(mode="json", exclude={"id", "skills", "package", "external_tools", "direct_tools"})


def _agent_row(user_id: str, record: AgentRecord) -> AgentRow:
    return AgentRow(id=record.id, owner_user_id=user_id, **_agent_values(record))


def _agent_record(row: AgentRow, *, package: AgentPackageBundle) -> AgentRecord:
    return AgentRecord(
        id=row.id,
        run_profiles=row.run_profiles or {},
        package=package,
        name=package.manifest.metadata.name,
        execution_policy=ExecutionPolicy.model_validate(row.execution_policy),
    )


def _not_found(message: str) -> SageV2Error:
    return SageV2Error(
        RuntimeErrorInfo(
            code="server.catalog.records.not_found",
            category=ErrorCategory.VALIDATION,
            message=message,
        )
    )
