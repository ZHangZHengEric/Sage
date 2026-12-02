import pytest

from app.v2.server.catalog.plugins import AGENT_DEFAULTS, plugin_options, validate_agent_plugins
from app.v2.server.config.plugins import validate_selections
from app.v2.desktop.backend.runtime_config import _tool_selection_component_config


def test_search_option_and_string_array_config_are_available_without_changing_defaults():
    option = next(item for item in plugin_options() if item["id"] == "sage.tool-selection.search")
    assert option["available"]
    assert "tool.selection-policy" in option["configurable_capabilities"]
    assert option["schema"]["properties"]["direct_tools"]["default"] == []
    selected = {"tool.selection-policy": {
        "plugin": option["id"], "config": {"direct_tools": ["turn_status", "load_skill"]},
    }}
    validate_agent_plugins(selected)
    assert validate_selections(selected)["tool.selection-policy"]["config"] == selected["tool.selection-policy"]["config"]
    assert _tool_selection_component_config(option["id"], selected["tool.selection-policy"]["config"]) == selected["tool.selection-policy"]["config"]
    assert AGENT_DEFAULTS["tool.selection-policy"] == "sage.tool-selection.llm"


def test_search_configuration_rejects_legacy_expansion_entry():
    with pytest.raises(ValueError):
        validate_selections({"tool.selection-policy": {
            "plugin": "sage.tool-selection.search", "config": {"direct_tools": ["tool_expand_tools"]},
        }})
