from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import cached_property
from typing import Literal
from sagents.v2.package.manifest.runtime import CapabilityBinding, CapabilitySelection
from sagents.v2.runtime.extensions import ExtensionScope

from sagents.v2.application import SAgentApplication
from sagents.v2.builder import SAgentBuilder
from sagents.v2.model.plugins.concurrency_budget import ModelConcurrencyBudget
from sagents.v2.model.provider import ModelProvider
from sagents.v2.runtime.observability.contracts import LogSink
from sagents.v2.runtime.execution.scheduler.plugins.ephemeral import (
    InMemoryScheduler,
    SchedulerQuotaGroup,
)

from app.v2.server.admin.service import AdminService
from app.v2.server.conversations.admission import RunAdmission
from app.v2.server.runtime.execution import ProcessExecution
from app.v2.server.runtime.loop import CatalogRunDependencies
from app.v2.server.catalog.service import CatalogService
from app.v2.server.conversations.a2a.service import A2AService
from app.v2.server.conversations.agui.service import ConversationService
from app.v2.server.identity.credentials import CredentialService
from app.v2.server.identity.context import RequestContexts
from app.v2.server.identity.service import IdentityService
from app.v2.server.identity.federation import DatabaseExternalIdentityStore
from app.v2.server.identity.sessions import DatabaseLoginSessionStore
from app.v2.server.config.concurrency import RunConcurrency, RunConcurrencyConfig
from app.v2.server.config.manifest import server_v2_manifest
from app.v2.server.runtime.official import install_sandbox
from app.v2.server.conversations.runs import RunService
from app.v2.server.skills.service import SkillCatalogService
from sagents.v2.skill.search import SkillSearchIndex
from app.v2.server.config.settings import ServerSettings
from app.v2.server.observability.logging import get_logger
from app.v2.server.runtime.integrations.a2a import A2APluginCache
from app.v2.server.database import Database
from app.v2.server.runtime.integrations.mcp import McpPluginCache
from app.v2.server.runtime.models import ServerModelClients
from app.v2.server.identity.key_repository import ApiKeyStore, DatabaseApiKeyStore
from app.v2.server.identity.repository import DatabaseUserStore, UserStore
from app.v2.server.catalog.repository import CatalogStore, DatabaseCatalogStore
from app.v2.server.skills.repository import DatabaseSkillStore, SkillStore
from app.v2.server.conversations.repository import DatabaseThreadIndex, ThreadIndex
from app.v2.server.storage import prepare_server_v2_storage
from app.v2.server.shutdown import shutdown_phase
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error

LOGGER = get_logger(__name__)

class ServerHost:
    @cached_property
    def agent_plugin_catalog(self):
        from app.v2.server.catalog.editor import build_plugin_catalog
        return build_plugin_catalog(self)

    def __init__(
        self,
        settings: ServerSettings,
        *,
        model_provider: ModelProvider | None = None,
        database: Database,
        users: UserStore | None = None,
        catalog_store: CatalogStore | None = None,
        threads: ThreadIndex | None = None,
        skills: SkillStore | None = None,
        api_keys: ApiKeyStore | None = None,
        package_authorizer=None,
        extensions=(),
    ) -> None:
        if database is None:
            raise RuntimeError("database is required")
        self.settings = settings
        self.log_sink: LogSink | None = None
        self.observability = None
        self.contexts = RequestContexts(settings.language)
        self.package_authorizer = package_authorizer
        from app.v2.server.observability.sql_provider import sql_observability_registration

        self._registrations = (
            sql_observability_registration(database, settings.data_root / "diagnostic-evidence"), *extensions,
        )
        from sagents.v2.runtime.extensions.official import builtin_extension_registry
        self.extensions = builtin_extension_registry()
        for registration in self._registrations:
            self.extensions.register(registration)
        self.agent_management = None
        self.package_queries = None
        self.rsi = None
        self.database = database

        self.paths = prepare_server_v2_storage(
            settings.data_root,
            linux_execution_uid=settings.linux_execution_uid,
            linux_execution_gid=settings.linux_execution_gid,
        )
        from app.v2.server.memory.workspace_indexes import WorkspaceIndexes
        self.workspace_indexes = WorkspaceIndexes(self.paths)
        self._concurrency_config = RunConcurrencyConfig(self.paths.data_root)
        self._run_quota: SchedulerQuotaGroup | None = None

        self.users = users if users is not None else DatabaseUserStore(database)
        self.catalog_store = (
            catalog_store if catalog_store is not None else DatabaseCatalogStore(database)
        )
        self.skills = skills if skills is not None else DatabaseSkillStore(database)
        self.threads = threads if threads is not None else DatabaseThreadIndex(database)
        self.identity = IdentityService(
            self.users,
            sessions=DatabaseLoginSessionStore(database),
            external_identities=DatabaseExternalIdentityStore(database),
            jwt_secret=settings.jwt_secret,
            jwt_expire_hours=settings.jwt_expire_hours,
        )
        self.skill_search_indexes: dict[str, SkillSearchIndex] = {}
        self.skill_catalog = SkillCatalogService(self.skills, self.paths.data_root)
        self.mcp_plugins = McpPluginCache()
        self.a2a_plugins = A2APluginCache()
        self.catalog = CatalogService(
            self.catalog_store,
            mcp_plugins=self.mcp_plugins,
            a2a_plugins=self.a2a_plugins,
            skills=self.skill_catalog,
            video_storage_profiles=settings.video_storage_profiles,
        )
        self.catalog.extensions = self.extensions
        self.catalog.tool_selection_default = server_v2_manifest(settings).runtime.capabilities.get("tool.selection-policy")
        self.credentials = CredentialService(
            api_keys if api_keys is not None else DatabaseApiKeyStore(database),
            self.catalog,
        )
        self.execution = ProcessExecution(fallback_model=model_provider)
        self.workspace_storage = None
        if settings.sandbox_plugin == "sage.sandbox.cube-volume":
            from app.v2.server.storage.cube_workspaces import CubeWorkspaceStorage
            self.workspace_storage = CubeWorkspaceStorage(self)
        self.skill_catalog.workspace_storage = self.workspace_storage
        self._application: SAgentApplication | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._background_closing = False
        self.conversations: ConversationService | None = None
        self.admin: AdminService | None = None
        self.a2a: A2AService | None = None
        self.im = None

    @property
    def application(self) -> SAgentApplication:
        if self._application is None:
            raise RuntimeError("Server v2 runtime is not started")
        return self._application

    def _catalog_run_dependencies(self) -> CatalogRunDependencies:
        return CatalogRunDependencies(
            settings=self.settings,
            paths=self.paths,
            catalog=self.catalog,
            skill_catalog=self.skill_catalog,
            execution=self.execution,
            application=self.application,
            mcp_plugins=self.mcp_plugins,
            a2a_plugins=self.a2a_plugins,
            contexts=self.contexts,
            agent_management=self.agent_management,
            users=self.users, keys=self.credentials.keys, threads=self.threads,
        )

    async def ready(self) -> bool:
        if self._application is None or self.agent_management is None:
            return False
        if not self._application.service("execution.dispatcher").ready:
            return False
        try:
            async with asyncio.timeout(1.0):
                return await self.database.ready()
        except TimeoutError:
            return False

    @property
    def diagnostics(self):
        return self.observability.diagnostics if self.observability is not None else None

    @property
    def supports_concurrency_hot_reload(self) -> bool:
        return self.settings.scheduler_plugin == "sage.scheduler.ephemeral"

    @property
    def run_concurrency(self) -> RunConcurrency:
        quota = self._run_quota
        if quota is None:
            raise RuntimeError("Server v2 runtime is not started")
        return RunConcurrency(
            max_concurrent_runs=quota.max_active,
            max_concurrent_runs_per_user=quota.max_per_tenant,
        )

    async def update_run_concurrency(self, limits: RunConcurrency) -> None:
        if not self.supports_concurrency_hot_reload:
            raise SageV2Error(RuntimeErrorInfo(
                code="server.concurrency.distributed_scheduler",
                category=ErrorCategory.CONFLICT,
                message="Hot reload requires the process-local scheduler.",
            ))
        quota, budget = self._run_quota, self.execution.model_budget
        if quota is None or budget is None:
            raise RuntimeError("Server v2 runtime is not started")
        async with quota.condition:
            # Serialize persistence with claims and other updates. Once the
            # rename succeeds, publish both limits without a cancellation point.
            self._concurrency_config.save(limits)
            quota.set_concurrency(limits.max_concurrent_runs, limits.max_concurrent_runs_per_user)
            budget.set_limit(limits.max_concurrent_runs)

    async def start(self) -> None:
        if self._application is not None:
            return
        self._background_closing = False
        self.__dict__.pop("agent_plugin_catalog", None)
        from app.v2.server.config.plugins import ServerPluginConfig

        self.settings = replace(
            self.settings,
            plugin_overrides=ServerPluginConfig(self.paths.data_root, registry=self.extensions).read(),
        )
        # Keep live limits out of composed Agent revisions and their hashes.
        limits = RunConcurrency.from_settings(self.settings)
        if self.supports_concurrency_hot_reload:
            limits = self._concurrency_config.read(limits)
        if self.log_sink is None:
            from app.v2.server.observability.logging import LoggingSettings, init_logging

            self.log_sink = init_logging(
                LoggingSettings(
                    level=self.settings.log_level,
                    format=self.settings.log_format,
                    directory=self.settings.log_directory,
                ),
                service_name="sage-server",
            )
        from app.v2.server.database.schema import create_host_schema

        await create_host_schema(self.database)
        await self.identity.start()
        await self.identity.ensure_admin(
            self.settings.admin_username, self.settings.admin_password
        )
        model_budget = ModelConcurrencyBudget(
            limits.max_concurrent_runs,
            max_waiting=self.settings.max_pending_runs,
        )
        run_quota = SchedulerQuotaGroup(
            limits.max_concurrent_runs,
            limits.max_concurrent_runs_per_user,
            self.settings.max_pending_runs,
            live_concurrency=self.supports_concurrency_hot_reload,
        )
        scheduler = InMemoryScheduler(
            quota_group=run_quota,
            max_pending_items=self.settings.max_pending_runs,
        )
        host_models: ServerModelClients | None = None
        try:
            self._run_quota = run_quota
            self.execution.model_budget = model_budget
            host_models = ServerModelClients(
                max_clients=self.settings.max_model_clients,
                video_storage_profiles=self.settings.video_storage_profiles,
            )
            self.execution.model_pool = host_models
            from app.v2.server.runtime.sdk_plugins import server_registrations, service_registration, service_selection, SCHEDULER_CONFIG_SCHEMA
            builder = SAgentBuilder()
            choices: dict[str, CapabilityBinding] = {}
            manifest = server_v2_manifest(self.settings)
            services: tuple[tuple[str, object, Literal["owned", "borrowed"]], ...] = (
                ("execution.model-budget", model_budget, "borrowed"),
                ("execution.scheduler", scheduler, "owned"),
                ("server.model-clients", host_models, "owned"),
            )
            for capability, value, ownership in services:
                scheduler_port = capability == "execution.scheduler"
                selection = manifest.runtime.selections(capability)[0] if scheduler_port else None
                if selection is not None and selection.plugin == "sage.scheduler.redis-distributed":
                    # Let the registered plugin own shared scheduling and its
                    # lifecycle, rather than replacing it with a local object.
                    continue
                builder.register(service_registration(capability, value, ownership=ownership,
                    dependencies=("server.model-clients",) if scheduler_port else (),
                    config_schema=SCHEDULER_CONFIG_SCHEMA if scheduler_port else None))
                choices[capability] = service_selection(capability, config=
                    selection.config if selection is not None else None)
            for registration in (*self._registrations, *server_registrations(self)):
                builder.register(registration)
            from app.v2.server.runtime.official import file_sandbox_registrations
            for registration in file_sandbox_registrations(self.settings):
                builder.register(registration)
                capability = registration.descriptor.provides[0].capability
                choices[capability] = service_selection(capability)
            choices["interface.protocol-adapter"] = (
                CapabilitySelection(plugin="sage.protocol.ag-ui", name="ag-ui", scope=ExtensionScope.PROCESS, config={"enable_sage_extensions": True}),
                CapabilitySelection(plugin="sage.protocol.a2a", name="a2a", scope=ExtensionScope.PROCESS),
            )
            manifest = server_v2_manifest(self.settings)
            runtime = manifest.runtime.model_copy(update={
                "capabilities": {**manifest.runtime.capabilities, **choices},
                "state_root": str(self.paths.sessions_root), "start_workers": False,
            })
            self._application = await builder.build(runtime=runtime)
            self.observability = self._application.service("observability.provider")
            from app.v2.server.observability.diagnostics import DatabaseDiagnostics
            from sagents.v2.runtime.observability.plugins.diagnostic_noop import UnavailableEvidence

            if not self.settings.diagnostics_enabled:
                self.observability.install_diagnostics(UnavailableEvidence())
            elif not isinstance(self.observability.diagnostics, DatabaseDiagnostics):
                self.observability.install_diagnostics(DatabaseDiagnostics(self.database, self.settings.data_root / "diagnostic-evidence"))
            store = self._application.service("session.store")
            self.observability.business_report_reader = getattr(store, "report_business_events", None)
            if not self.observability.performance_available:
                from app.v2.server.observability.performance import DatabasePerformance

                self.observability.install_performance(DatabasePerformance(self.database))
            old_logs = self.log_sink
            from app.v2.server.observability.logging import LoggingSettings, init_logging
            self.log_sink = init_logging(
                LoggingSettings(level=self.settings.log_level, format=self.settings.log_format),
                service_name="sage-server", sink=self.observability.logs,
            )
            if old_logs is not self.log_sink:
                old_logs.close()
            await install_sandbox(self.execution, self._application, self.settings)
            session_access = self._application.service("session.access")
            admission = RunAdmission(
                threads=self.threads,
                catalog=self.catalog,
                skills=self.skill_catalog,
                execution=self.execution,
                users=self.users, settings=self.settings,
                session_access=session_access, context_for=self.contexts.for_user,
            )
            runs = RunService(
                application=self._application,
                session_access=session_access,
                execution=self.execution, host=self,
                users=self.users, keys=self.credentials.keys, catalog=self.catalog, settings=self.settings,
            )
            self.conversations = ConversationService(
                threads=self.threads,
                admission=admission,
                runs=runs,
                application=self._application,
                session_access=session_access,
                log_sink=self.log_sink,
                context_for=self.contexts.for_user,
                language=self.settings.language,
            )
            self.admin = AdminService(
                users=self.users,
                threads=self.threads,
                catalog=self.catalog,
                skills=self.skill_catalog,
            )
            self.a2a = A2AService(
                threads=self.threads,
                catalog=self.catalog,
                admission=admission,
                runs=runs,
                application=self._application,
                session_access=session_access,
                context_for=self.contexts.for_a2a_key,
                language=self.settings.language,
                public_base_url=self.settings.public_base_url,
                settings=self.settings,
            )
            from app.v2.server.packages.recovery import (
                recover_pending_packages,
            )
            from app.v2.server.packages.management import ServerAgentManagement

            self.agent_management = ServerAgentManagement(
                self.paths.data_root / "managed",
                database=self.database,
                host=self,
                settings=self.settings,
                paths=self.paths,
                users=self.users,
                catalog=self.catalog,
                skills=self.skills,
                skill_catalog=self.skill_catalog,
                execution=self.execution,
                mcp_plugins=self.mcp_plugins,
                a2a_plugins=self.a2a_plugins,
                package_authorizer=self.package_authorizer,
                extensions=self._registrations,
                run_quota=run_quota,
                model_budget=model_budget,
                observability=self.observability,
                job_runtime=self.application.service("execution.job-runtime"),
            )
            self.package_queries = self.agent_management.queries
            from app.v2.server.optimization.service import ServerRsiService
            self.rsi = ServerRsiService(self, run_quota)
            from app.v2.server.im.service import IMService
            self.im = IMService(self)
            await self.im.initialize()
            # Restore archived Agents with the host services above before any
            # background intake can submit work to the dispatcher.
            self.workspace_indexes.start(
                self.execution.sandbox_provider.client if self.workspace_storage is not None else None
            )
            await self.application.service("execution.dispatcher").start()
            self.im.start_worker()
            self._track(asyncio.create_task(self._expire_approvals(runs), name="approval-expiration"))
            self._track(
                asyncio.create_task(
                    recover_pending_packages(
                        self.agent_management, self.users, self.contexts
                    ),
                    name="managed-recovery",
                )
            )
        except BaseException as exc:
            try:
                await self.close()
            except BaseException as close_exc:
                exc.add_note(f"server startup cleanup also failed: {close_exc}")
            try:
                await scheduler.close()
            except BaseException as close_exc:
                exc.add_note(f"scheduler cleanup also failed: {close_exc}")
            if host_models is not None:
                try:
                    await host_models.close()
                except BaseException as close_exc:
                    exc.add_note(f"model pool cleanup also failed: {close_exc}")
            raise

    async def close(self) -> None:
        self._background_closing = True
        if self.rsi is not None:
            with shutdown_phase("rsi"):
                await self.rsi.close()
            self.rsi = None
        if self.im is not None:
            with shutdown_phase("im"):
                await self.im.close()
        with shutdown_phase("identity"):
            await self.identity.close()
        with shutdown_phase("background_tasks"):
            while self._tasks:
                pending = tuple(self._tasks)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                self._tasks.difference_update(pending)
        # Stop acceptance/handoff before taking the product observer snapshot.
        with shutdown_phase("execution"):
            await self.execution.close()
        # Managed applications share host Jobs and model pool: close them first.
        if self.agent_management is not None:
            with shutdown_phase("agent_management"):
                await self.agent_management.close()
            self.agent_management = None
        self.package_queries = None
        self.conversations = None
        self.admin = None
        self.a2a = None
        if self._application is not None:
            with shutdown_phase("application"):
                await self._application.close()
        self._application = None
        await self.workspace_indexes.close()
        with shutdown_phase("skill_indexes"):
            for index in self.skill_search_indexes.values():
                await asyncio.to_thread(index.close)
        self.skill_search_indexes.clear()
        self.im = None
        self.observability = None
        self.log_sink = None
        self.execution.sandbox_provider = None
        self.execution.sandbox_grant_issuer = None
        self.mcp_plugins.clear()
        self.a2a_plugins.clear()
        self.execution.model_pool = None
        self.execution.model_budget = None
        self._run_quota = None

    async def _expire_approvals(self, runs):
        while True:
            more = False
            try:
                more = await runs.expire_approvals(self.threads, self.contexts.for_user)
            except Exception as exc:
                LOGGER.exception("approval.expiration.failed", "approval expiration pass failed", exc)
            await asyncio.sleep(0 if more else 60)

    def _track(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)
        if self._background_closing:
            task.cancel()

        def _done(completed: asyncio.Task[None]) -> None:
            self._tasks.discard(completed)
            if completed.cancelled():
                return
            error = completed.exception()
            if error is not None:
                LOGGER.exception(
                    "server.background.failed", "background task failed", error
                )

        task.add_done_callback(_done)
