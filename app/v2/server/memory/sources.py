"""Optional publication feed over the Server's existing workspace claims."""
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.memory.contracts import MemoryScope
from sagents.v2.memory.plugins.session_sources import SessionMemorySourceFeed
from sagents.v2.memory.sources import MemorySourcePage, read_source_evidence
from sagents.v2.runtime.extensions import CapabilityOffer, ExtensionDependency, ExtensionDescriptor, ExtensionRegistration, ExtensionScope


class ServerMemorySourceFeed:
    plugin_id = "com.sage.server.memory-source-feed"

    def __init__(self, store, threads, *, owner_id, catalog_agent_id, scopes, max_events=2000, authorize_source=None):
        from sagents.v2.contracts.principals import ActorRef, PrincipalType
        self.store, self.threads = store, threads
        self.owner_id, self.catalog_agent_id = owner_id, catalog_agent_id
        self.scopes, self.max_events = tuple(scopes), max_events
        self.authorize_source = authorize_source
        if any(scope.tenant_id != owner_id for scope in scopes):
            raise PermissionError("memory feed target belongs to another Server owner")
        self.context = RequestContext(actor=ActorRef(principal_id=owner_id, tenant_id=owner_id, principal_type=PrincipalType.USER))

    async def targets(self):
        return self.scopes

    def _selected(self, scope):
        if scope not in self.scopes:
            raise PermissionError("memory scope is outside selected Server targets")

    async def page(self, scope, *, cursor=None, limit=50):
        self._selected(scope)
        session_cursor, run_cursor = cursor if cursor else (None, None)
        page = await self.threads.workspace_session_page(scope.principal_id, self.catalog_agent_id,
                                                         owner_id=self.owner_id, cursor=session_cursor, limit=200)
        ids = tuple(page.session_ids + page.legacy_session_ids)
        reference = SessionMemorySourceFeed(self.store, context=self.context, scopes=(scope,), session_ids=ids, max_events=self.max_events)
        result = await reference.page(scope, cursor=run_cursor, limit=limit)
        next_cursor = (session_cursor, result.cursor) if result.cursor else (page.next_cursor, None) if page.next_cursor else None
        return MemorySourcePage(result.sources, next_cursor)

    async def read(self, scope, source):
        command = await self.authorize(scope, source)
        return await read_source_evidence(self.store,source,command,max_events=self.max_events)

    async def authorize(self, scope, source):
        root = source.root_scope or scope
        self._selected(root)
        claim = await self.threads.binding(source.root_session_id or source.session_id)
        if claim is not None and (claim.owner_id != self.owner_id or claim.tenant_id != root.principal_id or claim.agent_id != self.catalog_agent_id):
            raise PermissionError("memory source workspace ownership changed")
        reference = SessionMemorySourceFeed(self.store, context=self.context, scopes=(root,), session_ids=(source.root_session_id or source.session_id,), max_events=self.max_events)
        command = await reference.authorize(scope, source)
        if self.authorize_source is not None:
            await self.authorize_source(command)
        return command


def server_memory_source_registration(host):
    def factory(context, deps):
        config = context.config
        async def authorize(command):
            root = command
            for _ in range(32):
                origin = root.parent_run_id or root.background_of_run_id
                if not origin:
                    break
                root = await deps.require_unique("session.store").get_start_command(origin)
            if "server_v2.im" in root.config.metadata and (host.im is None or not await host.im.authorize_run(root)):
                raise PermissionError("IM source authorization was revoked")
        return ServerMemorySourceFeed(deps.require_unique("session.store"), host.threads,
            owner_id=config["owner_id"], catalog_agent_id=config["catalog_agent_id"],
            scopes=tuple(MemoryScope.model_validate(scope) for scope in config["scopes"]), max_events=config.get("max_events", 2000), authorize_source=authorize)
    return ExtensionRegistration(descriptor=ExtensionDescriptor(
        plugin_id=ServerMemorySourceFeed.plugin_id, name="Selected Server memory sources", version="2.2.0",
        description="Authorized paged publication recovery using existing workspace claims.",
        provides=(CapabilityOffer(capability="memory.source-feed", api_version="2"),),
        supported_scopes=frozenset({ExtensionScope.PROCESS}), default_scope=ExtensionScope.PROCESS,
        dependencies=(ExtensionDependency(capability="session.store"),),
        config_schema={"type": "object", "properties": {
            "owner_id": {"type": "string", "minLength": 1}, "catalog_agent_id": {"type": "string", "minLength": 1},
            "scopes": {"type": "array", "minItems": 1, "maxItems": 100}, "max_events": {"type": "integer", "minimum": 1, "maximum": 10000},
        }, "required": ["owner_id", "catalog_agent_id", "scopes"], "additionalProperties": False}), factory=factory)
