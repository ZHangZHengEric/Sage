"""Structured tools are discovered only through an explicit plugin selection."""
from sagents.v2.memory.engine import MemorySource
from sagents.v2.memory.contracts import MemoryQuery
from sagents.v2.tool import SideEffectLevel, ToolInvocation, tool
from sagents.v2.tool.contracts import ReconcileResult, ReconcileState, ResumeStrategy, ToolExecutionResult
from sagents.v2.contracts.items import JsonBlock
from sagents.v2.tool.decorated import DecoratedToolProvider
from sagents.v2.tool.provider import ToolProvider


class SemanticMemoryTools:
    def __init__(self, environment):
        service = environment.memory_service
        if service.engine is None:
            raise ValueError("semantic memory tools require memory.engine")
        self.service = service
        self.session_memory_service = getattr(environment, "session_memory_service", None)

    @tool(description="Search effective structured memory and authorized Session history as separate evidence groups.", side_effect_level=SideEffectLevel.READ)
    async def search_memory(self, query: str, top_k: int = 5, session_id: str | None = None,
                            invocation: ToolInvocation | None = None) -> dict:
        if not query.strip():
            raise ValueError("query cannot be empty")
        scope, _, _ = await self._operation(invocation, write=False)
        limit = max(1, min(top_k, 100))
        hits = await self.service.recall(MemoryQuery(scope=scope, text=query, limit=limit))
        session_results = []
        effective_session_id = session_id or invocation.call.owner_session_id
        if self.session_memory_service is not None and effective_session_id is not None:
            historical = await self.session_memory_service.recall(
                run_id=invocation.call.owner_run_id, session_id=effective_session_id,
                text=query, limit=limit, tool_call_id=invocation.call.tool_call_id)
            session_results = [
                {"memory_type": "session", "memory_id": hit.record.record_id,
                 "content": hit.record.content, "kind": f"conversation.{hit.record.role}",
                 "score": hit.score, "reason": hit.reason, "source": hit.record.source,
                 "metadata": {"session_id": hit.record.session_id, "position": hit.record.position}}
                for hit in historical
            ]
        run_id = invocation.call.owner_run_id
        excluded = (self.service.profile_versions.get(run_id, frozenset())
                    if invocation.call.idempotency_key.endswith(":automatic-memory-recall") else frozenset())
        effective = [
            {"memory_type": "effective", "memory_id": hit.record.memory_id,
             "summary": hit.record.summary or (hit.record.content if len(hit.record.content) <= 1000 else "Read the full memory with get_memory."),
             "kind": hit.record.kind, "revision": hit.record.revision, "status": hit.record.status,
             "updated_at": hit.record.updated_at.isoformat(),
             "expires_at": hit.record.expires_at.isoformat() if hit.record.expires_at else None,
             "sources": [source.model_dump(mode="json") for source in hit.record.sources]}
            for hit in hits if (hit.record.memory_id, hit.record.revision) not in excluded
        ]
        self.service.recalled_versions[run_id] = frozenset((hit.record.memory_id, hit.record.revision) for hit in hits)
        return {"status": "success", "query": query, "effective_memories": effective,
                "historical_evidence": session_results, "results": [*effective, *session_results][:limit]}

    async def release_run(self, run_id):
        await self.service.release_run(run_id)

    async def _operation(self, invocation, *, write):
        if invocation is None:
            raise ValueError("memory operations require a trusted Run invocation")
        if not (self.service.auto_write if write else self.service.recall_enabled):
            raise PermissionError("memory operation is disabled for this Agent")
        from sagents.v2.memory.sources import memory_publication_boundary
        boundary = await memory_publication_boundary(self.service.session_store,invocation.call.owner_run_id,invocation.request_context)
        command = boundary.command
        from sagents.v2.memory.sources import ENGINE_MARKER
        marker = command.config.metadata.get(ENGINE_MARKER)
        if marker is not None and marker.get("auto_write" if write else "recall") is not True:
            raise PermissionError("memory operation was not granted to this Run")
        from sagents.v2.memory.plugins._shared.identity import semantic_command_scope
        scope = semantic_command_scope(command,session_id=boundary.run.session_id,
            session_token=boundary.session_token,scope_mode=self.service.scope_mode)
        source = MemorySource(session_id=boundary.run.session_id, run_id=invocation.call.owner_run_id,
                              publication_id=f"tool:{invocation.call.tool_call_id}",session_token=boundary.session_token,scope=scope,
                              root_scope=semantic_command_scope(boundary.root_command,session_id=boundary.root_run.session_id,session_token=boundary.root_session_token),
                              root_session_id=boundary.root_run.session_id,root_session_token=boundary.root_session_token,
                              authority_generation=(marker or {}).get("authority_generation",0))
        pending = boundary.pending
        return scope, source, pending

    @tool(description="Read an active structured memory by ID and return its current revision.", side_effect_level=SideEffectLevel.READ)
    async def get_memory(self, memory_id: str, invocation: ToolInvocation | None = None) -> dict:
        scope, _, _ = await self._operation(invocation, write=False)
        record = await self.service.engine.get(scope, memory_id)
        return {"status": "success", "memory": record.context_value() if record else None}

    @tool(description="Remember an explicitly confirmed durable fact or preference. Pending review returns pending_publication.", side_effect_level=SideEffectLevel.WRITE,
          supports_reconciliation=True, resume_strategy=ResumeStrategy.RECONCILE)
    async def remember_memory(self, content: str, kind: str = "fact", invocation: ToolInvocation | None = None) -> dict:
        scope, source, pending = await self._operation(invocation, write=True)
        result = await self.service.engine.remember(scope, content, kind=kind, source=source, pending=pending,
                                                    idempotency_key=invocation.call.idempotency_key)
        return result.model_dump(mode="json")

    @tool(description="Correct a structured memory using the revision returned by get_memory.", side_effect_level=SideEffectLevel.WRITE,
          supports_reconciliation=True, resume_strategy=ResumeStrategy.RECONCILE)
    async def revise_memory(self, memory_id: str, expected_revision: int, content: str, invocation: ToolInvocation | None = None) -> dict:
        scope, source, pending = await self._operation(invocation, write=True)
        result = await self.service.engine.revise(scope, memory_id, expected_revision, content, source=source, pending=pending,
                                                  idempotency_key=invocation.call.idempotency_key)
        return result.model_dump(mode="json")

    @tool(description="Forget an active memory and suppress relearning from its old sources. Requires its current revision.", side_effect_level=SideEffectLevel.WRITE,
          supports_reconciliation=True, resume_strategy=ResumeStrategy.RECONCILE)
    async def forget_memory(self, memory_id: str, expected_revision: int, invocation: ToolInvocation | None = None) -> dict:
        scope, source, pending = await self._operation(invocation, write=True)
        result = await self.service.engine.forget(scope, memory_id, expected_revision, source=source, pending=pending,
                                                  idempotency_key=invocation.call.idempotency_key)
        return result.model_dump(mode="json")

    async def reconcile_memory(self, call, context):
        scope, source, _ = await self._operation(ToolInvocation(call, context), write=True)
        operation = {"remember_memory":"remember", "revise_memory":"revise", "forget_memory":"forget"}[call.tool_name]
        receipt = await self.service.engine.receipt_for_operation(scope, operation, source=source,
                                                                 idempotency_key=call.idempotency_key, **call.arguments)
        if receipt is None:
            from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo
            return ReconcileResult(operation_id=call.operation_id, state=ReconcileState.FAILED,
                error=RuntimeErrorInfo(code="memory.operation_not_applied",category=ErrorCategory.VALIDATION,
                    message="No durable memory receipt exists for this operation",safe_to_resume=True,
                    metadata={"side_effect_state":"not_applied"}))
        return ReconcileResult(operation_id=call.operation_id,state=ReconcileState.SUCCEEDED,
            result=ToolExecutionResult(operation_id=call.operation_id,tool_call_id=call.tool_call_id,
                                       content=(JsonBlock(value=receipt.model_dump(mode="json")),)))


def semantic_tool_provider(environment):
    service = environment.memory_service
    if service is None or service.engine is None:
        raise ValueError("semantic tools require the Run's selected memory.engine")
    from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
    if not isinstance(service.engine, SemanticMemoryEngine):
        raise ValueError("semantic tools require the semantic memory engine")
    from sagents.v2.tool.decorators import decorated_tool_definition
    methods = SemanticMemoryTools(environment)
    from sagents.v2.memory.sources import ENGINE_MARKER
    command = getattr(environment, "command", None)
    marker = command.config.metadata.get(ENGINE_MARKER) if command is not None else None
    from types import SimpleNamespace
    selected = {"release_run": methods.release_run}
    for name in ("search_memory", "get_memory", "remember_memory", "revise_memory", "forget_memory"):
        method = getattr(methods, name)
        definition = decorated_tool_definition(method)
        enabled = service.recall_enabled if definition.side_effect_level == SideEffectLevel.READ else service.auto_write
        if marker is not None:
            enabled = enabled and marker.get("recall" if definition.side_effect_level == SideEffectLevel.READ else "auto_write") is True
        if enabled:
            selected[name] = method
            if definition.side_effect_level == SideEffectLevel.WRITE:
                selected["reconcile_" + name] = methods.reconcile_memory
    provider = DecoratedToolProvider(SimpleNamespace(**selected))
    return ToolProvider(provider, provider)


class SemanticMemoryToolPlugin:
    """Standard workspace tools with structured memory replacing legacy search."""

    plugin_id = "sage.memory.tools.semantic"
    name = "Structured memory tools"
    description = "Standard workspace tools with structured search, remember, correction, forget and details."

    def __init__(self, environment, runtime):
        from sagents.v2.tool.composite import CompositeToolCatalog, ExcludingToolCatalog, RoutedToolExecutor
        from sagents.v2.tool.plugins.official import OfficialToolPlugin
        self.environment = environment
        semantic = semantic_tool_provider(environment)
        official = OfficialToolPlugin(runtime)
        self.catalog = CompositeToolCatalog((
            ExcludingToolCatalog(official.catalog, {"search_memory"}), semantic.catalog,
        ))
        routes = {definition.name: official.executor for definition in official.definitions
                  if definition.name != "search_memory"}
        routes.update({definition.name: semantic.executor for definition in semantic.catalog.definitions})
        self.executor = RoutedToolExecutor(routes)

    async def close(self):
        await self.environment.memory_service.release_run(self.environment.run_id)
