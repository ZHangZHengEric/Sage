"""Builtin tools default to workspace search and honor saved choices."""

from dataclasses import replace

import pytest

from app.v2.server.config.manifest import server_v2_manifest, server_v2_run_manifest
from app.v2.server.config.plugins import SERVER_DEFAULTS, ServerPluginConfig, revision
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


def test_explicit_builtin_selection_is_preserved_without_mutating_the_saved_revision():
    old = CapabilitySelection(plugin="sage.tool.official", name="official", grant_tools=True)
    package = RuntimeConfig(capabilities={"tool.provider": old})
    selected = select_run_capabilities({}, package, run_selections(owner="alice"))
    tools = RuntimeConfig(capabilities=selected).selections("tool.provider")
    assert tools[0] == old
    assert tools[0].grant_tools
    assert len(tools) == 2
    assert package.selections("tool.provider") == (old,)


def test_same_tool_plugin_merges_agent_parameters_with_system_budgets():
    base = {"tool.provider": CapabilitySelection(plugin="sage.tool.workspace-memory",
        config={"max_files": 32, "max_total_bytes": 1048576})}
    package = RuntimeConfig(capabilities={"tool.provider": CapabilitySelection(
        plugin="sage.tool.workspace-memory", config={"max_files": 17})})
    selected = select_run_capabilities(base, package, run_selections(owner="alice"))
    tools = RuntimeConfig(capabilities=selected).selections("tool.provider")
    assert tools[0].config == {"max_files": 17, "max_total_bytes": 1048576}


def test_resetting_editor_plugins_preserves_package_owned_tool_composition():
    from app.v2.server.catalog.records import UserCatalog, upsert_agent
    from sagents.v2.agent.management import AgentPackageBundle

    record = AgentRecord(id="custom-agent", name="Custom")
    bundle = record.package_bundle.model_dump(mode="json")
    tools = [{"plugin": "custom.tools", "name": "custom"}, {"plugin": "sage.tool.official"}]
    bundle["manifest"]["runtime"]["capabilities"]["tool.provider"] = tools
    record = record.model_copy(update={"package": AgentPackageBundle.model_validate(bundle)})
    updated, _ = upsert_agent(UserCatalog(agents=[record]), {"id": record.id, "name": "Renamed", "plugins": {}})
    assert updated.package_bundle.manifest.runtime.selections("tool.provider") == record.package_bundle.manifest.runtime.selections("tool.provider")


def test_plugin_catalog_and_system_defaults_report_the_active_tool_bundle(client):
    user, _ = identity(client, "workspace-tool-default")
    catalog = client.get("/api/plugins", headers=user)
    assert catalog.status_code == 200, catalog.text
    assert catalog.json()["data"]["defaults"]["tool.provider"] == "sage.tool.workspace-memory"
    assert "tool.provider" in catalog.json()["data"]["configurable"]
    system = client.get("/api/plugins/server", headers=admin_headers(client))
    assert system.status_code == 200, system.text
    assert system.json()["data"]["defaults"]["tool.provider"]["plugin"] == "sage.tool.workspace-memory"
    assert "tool.provider" in system.json()["data"]["configurable"]


@pytest.mark.parametrize("plugin,config", [
    ("sage.tool.official", {}),
    ("sage.tool.workspace-memory", {"max_files": 32, "max_total_bytes": 1048576}),
])
def test_system_choice_saves_pending_and_is_used_after_startup(client, plugin, config):
    host = client.app.state.service
    admin = admin_headers(client)
    initial = client.get("/api/plugins/server", headers=admin).json()["data"]
    saved = client.put("/api/plugins/server", headers=admin, json={
        "revision": initial["revision"], "changes": {"tool.provider": {"plugin": plugin, "config": config}},
    })
    assert saved.status_code == 200, saved.text
    data = saved.json()["data"]
    assert data["saved"]["tool.provider"]["plugin"] == plugin
    assert data["saved"]["tool.provider"]["config"] == config
    assert "tool.provider" in data["pending"]
    assert host.settings.plugin_overrides.get("tool.provider") is None
    assert client.get("/api/plugins/server", headers=admin).json()["data"]["saved"] == data["saved"]

    # Startup consumes the persisted snapshot, and both materialization paths
    # must use it instead of run_selections' fallback deployment default.
    settings = replace(host.settings, plugin_overrides=ServerPluginConfig(host.paths.data_root).read())
    runtime = server_v2_manifest(settings).runtime
    agent = AgentRecord(id="existing", name="Existing")
    for package in (RuntimeConfig(), server_v2_run_manifest(settings, agent=agent).runtime):
        selected = select_run_capabilities(runtime.capabilities, package, run_selections(owner="alice"))
        tools = RuntimeConfig(capabilities=selected).selections("tool.provider")
        assert tools[0].plugin == plugin
        assert tools[0].config == config
        assert tools[-1].plugin == "com.sage.server.run.tool-provider"
        assert tools[-1].grant_tools
    reset = client.put("/api/plugins/server", headers=admin, json={
        "revision": data["revision"], "changes": {"tool.provider": None},
    })
    assert reset.status_code == 200, reset.text
    assert "tool.provider" not in reset.json()["data"]["saved"]


@pytest.mark.parametrize("system,agent", [
    ("sage.tool.workspace-memory", "sage.tool.official"),
    ("sage.tool.official", "sage.tool.workspace-memory"),
])
def test_agent_override_roundtrips_and_is_used_instead_of_system_default(client, system, agent):
    user, _ = identity(client, "configurable-tool-agent")
    config = {"max_files": 17} if agent == "sage.tool.workspace-memory" else {}
    response = client.post("/api/agents", headers=user, json={
        "name": "Custom tools", "plugins": {"tool.provider": {"plugin": agent, "config": config}},
    })
    assert response.status_code == 200, response.text
    agent_id = response.json()["data"]["id"]
    saved = client.get(f"/api/agents/{agent_id}", headers=user).json()["data"]
    package = RuntimeConfig.model_validate(saved["package"]["manifest"]["runtime"])
    base = {"tool.provider": CapabilitySelection(plugin=system)}
    selected = select_run_capabilities(base, package, run_selections(owner="alice"))
    tools = RuntimeConfig(capabilities=selected).selections("tool.provider")
    assert tools[0].plugin == agent
    assert tools[0].config == config
    assert tools[-1].grant_tools
    response = client.put(f"/api/agents/{agent_id}", headers=user, json={"name": "Custom tools", "plugins": {}})
    assert response.status_code == 200, response.text
    package = RuntimeConfig.model_validate(response.json()["data"]["package"]["manifest"]["runtime"])
    selected = select_run_capabilities(base, package, run_selections(owner="alice"))
    assert RuntimeConfig(capabilities=selected).selections("tool.provider")[0].plugin == system


@pytest.mark.parametrize("plugin,config", [
    ("sage.tool.workspace-memory", {"max_files": 0}),
    ("sage.tool.official", {"max_files": 12}),
    ("sage.tool.mcp", {}),
    ("sage.tool.ephemeral", {}),
])
def test_builtin_choices_validate_parameters_and_keep_additive_tools_out(client, plugin, config):
    user, _ = identity(client, "invalid-tool-agent")
    selection = {"tool.provider": {"plugin": plugin, "config": config}}
    response = client.post("/api/agents", headers=user, json={"name": "Invalid", "plugins": selection})
    assert response.status_code in (400, 422), response.text
    admin = admin_headers(client)
    initial = client.get("/api/plugins/server", headers=admin).json()["data"]
    response = client.put("/api/plugins/server", headers=admin, json={"revision": initial["revision"], "changes": selection})
    assert response.status_code == 422, response.text
    assert client.get("/api/plugins/server", headers=admin).json()["data"]["saved"] == initial["saved"]
