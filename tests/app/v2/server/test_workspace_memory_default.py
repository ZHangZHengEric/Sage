"""All Server Agents inherit the workspace-aware builtin tool bundle."""

from app.v2.server.config.manifest import server_v2_manifest, server_v2_run_manifest
from app.v2.server.config.plugins import SERVER_DEFAULTS
from app.v2.server.catalog.records import AgentRecord
from app.v2.server.runtime.sdk_plugins import run_selections, select_run_capabilities
from sagents.v2.package.manifest.runtime import CapabilitySelection, RuntimeConfig
from tests.app.v2.server.conftest import make_settings
from tests.app.v2.server.test_file_downloads import identity
from tests.app.v2.server.test_session_diagnostics import admin_headers


def test_system_and_run_defaults_use_workspace_memory(tmp_path):
    assert SERVER_DEFAULTS["tool.provider"] == "sage.tool.workspace-memory"
    host = server_v2_manifest(make_settings(tmp_path)).runtime
    assert host.selections("tool.provider")[0].plugin == "sage.tool.workspace-memory"
    product = run_selections(owner="alice")
    assert product["tool.provider"][0].plugin == "sage.tool.workspace-memory"
    assert product["tool.provider"][1].plugin == "com.sage.server.run.tool-provider"
    assert product["tool.provider"][1].grant_tools


def test_all_existing_catalog_agents_inherit_new_tool_default_without_rewriting_packages(tmp_path):
    host = server_v2_manifest(make_settings(tmp_path)).runtime
    for owner, agent_id in (("alice", "existing-agent"), ("bob", "personal-agent")):
        agent = AgentRecord(id=agent_id, name=agent_id)
        before = agent.package_bundle.model_dump(mode="json")
        declared = server_v2_run_manifest(make_settings(tmp_path), agent=agent).runtime
        choices = select_run_capabilities(host.capabilities, declared, run_selections(owner=owner))
        tools = RuntimeConfig(capabilities=choices).selections("tool.provider")
        assert tools[0].plugin == "sage.tool.workspace-memory"
        assert tools[-1].config["owner"] == owner
        assert agent.package_bundle.model_dump(mode="json") == before


def test_explicit_old_builtin_selection_is_upgraded_without_mutating_the_saved_revision():
    old = CapabilitySelection(plugin="sage.tool.official", name="official", grant_tools=True)
    package = RuntimeConfig(capabilities={"tool.provider": old})
    selected = select_run_capabilities({}, package, run_selections(owner="alice"))
    tools = RuntimeConfig(capabilities=selected).selections("tool.provider")
    assert tools[0].plugin == "sage.tool.workspace-memory"
    assert tools[0].name == "default"
    assert tools[0].grant_tools
    assert len(tools) == 2
    assert package.selections("tool.provider") == (old,)


def test_plugin_catalog_and_system_defaults_report_the_active_tool_bundle(client):
    user, _ = identity(client, "workspace-tool-default")
    catalog = client.get("/api/plugins", headers=user)
    assert catalog.status_code == 200, catalog.text
    assert catalog.json()["data"]["defaults"]["tool.provider"] == "sage.tool.workspace-memory"
    system = client.get("/api/plugins/server", headers=admin_headers(client))
    assert system.status_code == 200, system.text
    assert system.json()["data"]["defaults"]["tool.provider"]["plugin"] == "sage.tool.workspace-memory"
