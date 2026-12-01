"""Bounded polling over explicit authorized Sessions, including late publication.

The metadata cursor pages one sweep by creation order. Each completed sweep
starts again at the beginning; it is NOT a publication watermark. This ensures
a snapshot published late is found on a later sweep.
"""
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.errors import ErrorCategory, NotFoundError, SageV2Error
from sagents.v2.contracts.run_state import RunState
from sagents.v2.memory.contracts import MemoryScope
from sagents.v2.memory.sources import ENGINE_MARKER, MemorySourcePage, published_run_source, read_source_evidence


class SessionMemorySourceFeed:
    plugin_id = "sage.memory.source-feed.sessions"
    name = "Selected Session publication feed"
    description = "Authorized bounded polling over a host-selected Session set."

    def __init__(self, store, *, context: RequestContext, scopes: tuple[MemoryScope, ...], session_ids, max_events=2000):
        if not scopes or len(scopes) > 100:
            raise ValueError("select between 1 and 100 memory scopes")
        if any(s.tenant_id != context.actor.tenant_id for s in scopes):
            raise PermissionError("source feed scopes belong to another tenant")
        self.store, self.context, self.scopes = store, context, scopes
        self.session_ids = session_ids
        self.max_events = max_events

    async def targets(self):
        return self.scopes

    async def _sessions(self, scope):
        if scope not in self.scopes:
            raise PermissionError("scope is outside the selected source feed")
        values = await self.session_ids(scope) if callable(self.session_ids) else self.session_ids
        if len(values) > 200:
            raise ValueError("selected Session feed exceeds its 200-Session scan budget")
        sessions = set()
        for session_id in values:
            try:
                await self.store.authorize_session_actor(session_id, self.context)
                descendants = await self.store.list_descendant_sessions(session_id)
            except NotFoundError as exc:
                if exc.info.code != "session.not_found":
                    raise
                continue
            sessions.add(session_id)
            sessions.update(row.session_id for row in descendants)
            if len(sessions) > 200:
                raise ValueError("selected Session tree exceeds its 200-Session scan budget")
        return tuple(sorted(sessions))

    async def page(self, scope, *, cursor=None, limit=50):
        sessions = await self._sessions(scope)
        if not sessions:
            return MemorySourcePage((), None)
        if cursor is not None and cursor[0] not in sessions:
            cursor = None
        rows = await self.store.authorized_run_metadata_page(sessions, self.context, after=cursor,
                                                              limit=limit, states=(RunState.COMPLETED,))
        sources = []
        for row in rows:
            try:
                command = await self.store.get_start_command(row.run_id)
            except NotFoundError:
                continue
            marker = command.config.metadata.get(ENGINE_MARKER, {})
            if (marker.get("auto_write") is not True or marker.get("plugin") != "sage.memory.engine.semantic"
                    or marker.get("agent_id", command.agent_id) != command.agent_id):
                continue
            try:
                source = await published_run_source(self.store, row.run_id, self.context)
            except (PermissionError, NotFoundError):
                continue
            if source is not None and source.root_scope == scope:
                sources.append(source)
        after = (rows[-1].session_id, rows[-1].created_at.isoformat(), rows[-1].run_id) if len(rows) == limit else None
        return MemorySourcePage(tuple(sources), after)

    async def authorize(self, scope, source):
        from sagents.v2.contracts.errors import NotFoundError
        try:
            actual = await published_run_source(self.store, source.run_id, self.context)
        except NotFoundError as exc:
            raise PermissionError("memory source was deleted") from exc
        except SageV2Error as exc:
            if exc.info.category == ErrorCategory.AUTHORIZATION:
                raise PermissionError("memory source authorization was revoked") from exc
            raise
        if actual != source:
            raise PermissionError("source is missing, unpublished or changed")
        root = source.root_scope or scope
        if root not in self.scopes:
            raise PermissionError("memory source root is outside the selected targets")
        sessions = await self.session_ids(root) if callable(self.session_ids) else self.session_ids
        if (source.root_session_id or source.session_id) not in sessions:
            raise PermissionError("learning source is outside the selected Session trees")
        command = await self.store.get_start_command(source.run_id)
        marker = command.config.metadata.get(ENGINE_MARKER, {})
        if source.scope != scope or marker.get("auto_write") is not True:
            raise PermissionError("source memory authorization was not granted")
        return command

    async def read(self, scope, source):
        command = await self.authorize(scope, source)
        return await read_source_evidence(self.store, source, command, max_events=self.max_events)
