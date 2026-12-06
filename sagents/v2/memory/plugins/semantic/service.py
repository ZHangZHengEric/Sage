"""Run coordination owned by the optional structured memory plugin."""

from sagents.v2.memory.plugins._shared.identity import semantic_command_scope
from sagents.v2.memory.service import MemoryService
from sagents.v2.memory.sources import ENGINE_MARKER, published_run_source


class SemanticMemoryService(MemoryService):
    def __init__(self, provider, *, engine, recall_enabled=True, auto_write=True, **kwargs):
        super().__init__(provider, **kwargs)
        self.engine = engine
        self.recall_enabled = recall_enabled
        self.auto_write = auto_write
        self.profile_versions = {}
        self.recalled_versions = {}

    async def scope_for_run(self, run_id, context):
        if self.session_store is None:
            raise ValueError("Memory lookup requires the canonical Session store")
        run = await self.session_store.get_run(run_id)
        await self.session_store.authorize_session_actor(run.session_id, context)
        command = await self.session_store.get_start_command(run_id)
        session = await self.session_store.get_session(run.session_id)
        return semantic_command_scope(command, session_id=run.session_id,
            session_token=session.created_at.isoformat(timespec="microseconds"), scope_mode=self.scope_mode)

    async def recall(self, query):
        if not self.recall_enabled:
            raise PermissionError("memory recall is disabled for this Agent")
        return await self.engine.recall(query)

    async def ingest_committed_run(self, run, context, session_store):
        try:
            command = await session_store.get_start_command(run.run_id)
            marker = command.config.metadata.get(ENGINE_MARKER, {})
            if marker.get("agent_id", command.agent_id) != command.agent_id or marker.get("auto_write") is not True:
                return
            source = await published_run_source(session_store, run.run_id, context)
            if source is not None:
                await self.engine.on_committed(source.scope, source)
        except Exception as exc:
            # Publication is already canonical; downstream learning cannot undo it.
            if self.on_error is not None:
                await self.on_error(exc)

    async def release_run(self, run_id):
        self.profile_versions.pop(run_id, None)
        self.recalled_versions.pop(run_id, None)
