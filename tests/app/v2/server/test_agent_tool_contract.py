import pytest
from fastapi.testclient import TestClient

from app.v2.server.main import create_app
from tests.app.v2.server.test_external_chat import make_host
from tests.app.v2.server.conftest import register_and_login


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(make_host(tmp_path))) as client:
        token = register_and_login(client)
        client.headers["Authorization"] = "Bearer " + token
        yield client


@pytest.mark.parametrize("direct", [None, [], ["file_read"]])
def test_direct_tools_round_trip_through_create_detail_and_list(client, direct):
    body = {"name": "Direct tools", "tools": ["file_read", "file_write"]}
    expected = ["file_read", "file_write"] if direct is None else direct
    if direct is not None:
        body["direct_tools"] = direct
    response = client.post("/api/agents", json=body)
    assert response.status_code == 200, response.text
    agent = response.json()["data"]
    assert agent["direct_tools"] == expected
    assert agent["package"]["manifest"]["agents"][agent["id"]].get("direct_tools", []) == expected
    detail = client.get("/api/agents/" + agent["id"])
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["direct_tools"] == expected
    listed = client.get("/api/agents")
    assert listed.status_code == 200, listed.text
    assert next(item for item in listed.json()["data"] if item["id"] == agent["id"])["direct_tools"] == expected


def test_direct_tool_edits_preserve_omissions_and_prune_removed_scope(client):
    response = client.post("/api/agents", json={"name": "Direct tools", "tools": ["file_read", "file_write"]})
    assert response.status_code == 200, response.text
    path = "/api/agents/" + response.json()["data"]["id"]
    for changes, expected in [
        ({"direct_tools": ["file_read"]}, ["file_read"]),
        ({"description": "Unrelated edit"}, ["file_read"]),
        ({"tools": ["file_write"]}, []),
        ({"tools": ["file_read", "file_write"]}, ["file_read"]),
        ({"direct_tools": []}, []),
        ({"description": "Keep explicit empty selection"}, []),
    ]:
        saved = client.put(path, json={"name": "Direct tools", **changes})
        assert saved.status_code == 200, saved.text
        assert saved.json()["data"]["direct_tools"] == expected
        assert client.get(path).json()["data"]["direct_tools"] == expected


@pytest.mark.parametrize("body", [
    {"name": "Outside scope", "tools": ["file_read"], "direct_tools": ["file_write"]},
    {"name": "Over limit", "tools": ["file_read"], "direct_tools": ["file_read"],
     "plugins": {"tool.selection-policy": {"plugin": "sage.tool-selection.search", "config": {"max_direct_tools": 0}}}},
])
def test_direct_tool_scope_and_count_are_rejected_at_the_api(client, body):
    response = client.post("/api/agents", json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error_detail"] != "request validation failed"


@pytest.mark.parametrize("path", ["/api/tools", "/api/tools/options", "/api/agents/editor-resources"])
def test_tool_catalog_apis_preserve_deferred_loading(client, path):
    response = client.get(path)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    tools = data["tools"] if isinstance(data, dict) else data
    assert tools
    assert all(isinstance(item["defer_loading"], bool) for item in tools)

