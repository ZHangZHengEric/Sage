from sagents.v2.memory.plugins.semantic.admission import SemanticMemoryAdmission
import pytest

from app.v2.server.conversations.bindings import SessionBinding, WorkspaceSessionPage
from app.v2.server.memory.sources import ServerMemorySourceFeed
from app.v2.server.config.plugins import SERVER_DEFAULTS
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.memory.identity import command_memory_scope
from sagents.v2.runtime.kernel import HarnessRuntime
from sagents.v2.runtime.session import EphemeralSessionStore
from tests.sagents.v2.test_memory_source_feed import complete


async def test_server_feed_is_selected_scoped_and_rechecks_current_ownership():
    context = RequestContext(actor=ActorRef(principal_id="alice",tenant_id="alice",principal_type=PrincipalType.USER))
    runtime = HarnessRuntime(EphemeralSessionStore(), run_admission=SemanticMemoryAdmission({"plugin":"sage.memory.engine.semantic","manifest_hash":"test","entrypoint":"agent",
        "agents":{"agent":{"auto_write":True,"recall":False,"scope":"agent"}}}))
    run = await complete(runtime,"root",context=context)
    scope = command_memory_scope(await runtime.session_store.get_start_command(run.run_id))
    class Index:
        owner = "alice"
        async def workspace_session_page(self, tenant_id, agent_id, *, owner_id, cursor=None, limit=200):
            assert (owner_id,tenant_id,agent_id) == ("alice","alice","catalog-agent")
            return WorkspaceSessionPage([run.session_id],[],None)
        async def binding(self, session_id):
            return SessionBinding(session_id,self.owner,"alice","catalog-agent")
    index = Index()
    feed = ServerMemorySourceFeed(runtime.session_store,index,owner_id="alice",catalog_agent_id="catalog-agent",scopes=(scope,))
    page = await feed.page(scope)
    assert len(page.sources) == 1
    assert (await feed.read(scope,page.sources[0])).events
    index.owner = "foreign"
    with pytest.raises(PermissionError,match="ownership"):
        await feed.authorize(scope,page.sources[0])
    with pytest.raises(PermissionError):
        await feed.page(scope.model_copy(update={"principal_id":"foreign"}))


def test_server_defaults_do_not_activate_new_memory_plugins():
    assert "memory.engine" not in SERVER_DEFAULTS
    assert "memory.source-feed" not in SERVER_DEFAULTS
    assert "context.segment-provider" not in SERVER_DEFAULTS


def test_managed_sqlite_inherits_server_memory_root_without_path(tmp_path, monkeypatch):
    from dataclasses import replace
    from app.v2.server.config.settings import ServerSettings
    from app.v2.server.config.manifest import _runtime_capabilities
    from app.v2.server.config.plugins import validate_selections
    monkeypatch.setenv("SAGE_SERVER_MYSQL_URL","mysql://test:test@localhost/test")
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "test-managed-memory-secret-at-least-32-bytes")
    settings = ServerSettings.from_env(data_root=tmp_path)
    official = _runtime_capabilities(settings)["memory.provider"]
    changes = validate_selections({"memory.provider":{"plugin":"sage.memory.managed-sqlite"}})
    selected = _runtime_capabilities(replace(settings,plugin_overrides=changes))["memory.provider"]
    assert selected.config == {"root":official.config["root"]}
    assert selected.config["root"] == str(tmp_path / "runtime" / "memory")
    with pytest.raises(ValueError):
        validate_selections({"memory.provider":{"plugin":"sage.memory.managed-sqlite","config":{"path":"unused.sqlite3"}}})


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("inherited_builtin", [False, True])
def test_catalog_selects_semantic_tools_only_with_explicit_engine(enabled, inherited_builtin):
    from app.v2.server.runtime.sdk_plugins import run_selections, select_run_capabilities
    from sagents.v2.package.manifest.runtime import CapabilitySelection, RuntimeConfig
    base = {"memory.engine": CapabilitySelection(plugin="sage.memory.engine.semantic")} if enabled else {}
    product = run_selections(owner="alice")
    package = RuntimeConfig(capabilities={"tool.provider": product["tool.provider"][0]} if inherited_builtin else {})
    selected = select_run_capabilities(base, package, product)
    tools = RuntimeConfig(capabilities=selected).selections("tool.provider")
    assert tools[0].plugin == ("sage.memory.tools.semantic" if enabled else "sage.tool.workspace-memory")
    assert tools[1] == product["tool.provider"][1]
    declared = RuntimeConfig(capabilities={"tool.provider":CapabilitySelection(plugin="custom.tools")})
    custom = RuntimeConfig(capabilities=select_run_capabilities(base, declared, product)).selections("tool.provider")
    assert custom[0].plugin == "custom.tools"
    assert custom[1] == product["tool.provider"][1]
