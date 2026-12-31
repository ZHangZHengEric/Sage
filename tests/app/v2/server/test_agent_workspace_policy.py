from fastapi.testclient import TestClient

from app.v2.server.main import create_app
from sagents.v2.testing.plugins import ScriptedModelProvider
from tests.app.v2.server.conftest import make_test_service
from tests.app.v2.server.test_a2a_resume import _step
from tests.app.v2.server.test_run_profiles import post, setup


def test_visitor_workspace_policy(tmp_path):
    seen = {}
    actions = {
        "attachment": ("file_read", {"file_path": "attachments/input.txt"}),
        "identity": ("file_read", {"file_path": "SOUL.md"}),
        "prefix": ("file_read", {"file_path": "attachments-old/input.txt"}),
        "escape": ("file_read", {"file_path": "attachments/../SOUL.md"}),
        "link": ("file_read", {"file_path": "attachments/link"}),
        "output": (
            "file_write",
            {"file_path": "deliveries/result.txt", "content": "done"},
        ),
        "overwrite": ("file_write", {"file_path": "SOUL.md", "content": "changed"}),
        "output-read": ("file_read", {"file_path": "deliveries/result.txt"}),
    }

    class Model(ScriptedModelProvider):
        async def _claim_step(self, request):
            if request.metadata.get("purpose") == "memory_recall_query":
                return _step(99, '{"query":""}')
            cmd = await host.application.runtime.session_store.get_start_command(
                request.run_id
            )
            rid = cmd.config.metadata["server_v2.external.run_id"]
            if rid != "partner":
                assert not cmd.config.execution_snapshot.policy["process"]["enabled"]
            seen.setdefault(rid, []).append(request)
            if rid in actions and len(seen[rid]) == 1:
                return _step(len(seen), "", *actions[rid])
            return _step(100, "ok")

    host = make_test_service(tmp_path, model_provider=Model(()))
    with TestClient(create_app(host)) as client:
        base, owner, profiles = setup(client)
        agent = base.split("/")[-1]
        root = host.paths.workspace_path("one", agent)
        for folder in ("attachments", "attachments-old", "deliveries"):
            (root / folder).mkdir(parents=True, exist_ok=True)
        (root / "SOUL.md").write_text("old-persona-secret")
        (root / "attachments-old/input.txt").write_text("prefix-secret")
        (root / "attachments/input.txt").write_text("valid-attachment")
        (root / "attachments/link").symlink_to(root / "SOUL.md")
        policy = {
            "claw_mode": False,
            "read_dirs": ["attachments"],
            "write_dirs": ["deliveries"],
        }
        body = dict(
            name="Visitor",
            tools=["file_read", "file_write", "search_memory"],
            tool_approval={"default": "auto_approve"},
            run_profiles=profiles,
        )
        for invalid in ("", ".", "..", "a/../b", "/root", "a\\b"):
            assert (
                client.put(
                    base,
                    headers=owner,
                    json={
                        **body,
                        "sandbox": {"read_dirs": [invalid]},
                    },
                ).status_code
                == 422
            )
        for sandbox in (policy, {"network": "none"}):
            saved = client.put(base, headers=owner, json={**body, "sandbox": sandbox})
            assert saved.status_code == 200, saved.text
            assert saved.json()["data"]["sandbox"] == {"network": "none", **policy}
        for rid in actions:
            response = post(
                client,
                base,
                rid,
                "async" if rid == "output" else "standard",
                runtimeContext={"persona": "shared-persona"},
            )
            assert "RUN_FINISHED" in response.text, response.text
            assert len(seen[rid]) >= 2
            assert "old-persona-secret" not in str(seen[rid])
            assert "prefix-secret" not in str(seen[rid])
        for rid in ("identity", "prefix", "overwrite", "output-read"):
            assert "permission" in str(seen[rid][1].messages[-1]).lower()
        assert "shared-persona" in str(seen["attachment"][0])
        assert "valid-attachment" in str(seen["attachment"][-1].messages)
        assert (root / "deliveries/result.txt").read_text() == "done"
        assert (root / "SOUL.md").read_text() == "old-persona-secret"
        assert not (root / "AGENT.md").exists()
        visitor_key = client.headers["Authorization"]
        partner = client.post(
            "/api/agents", headers=owner, json={"name": "Partner"}
        ).json()["data"]["id"]
        key = client.post(
            "/api/keys", headers=owner, json={"agent_id": partner}
        ).json()["data"]["api_key"]
        client.headers["Authorization"] = "Bearer " + key
        client.headers["SAGE-AGENT-ID"] = partner
        response = post(
            client, "/api/agents/" + partner, "partner", threadId="partner-thread"
        )
        assert "RUN_FINISHED" in response.text, response.text
        partner_root = host.paths.workspace_path("one", partner)
        names = ("AGENT.md", "SOUL.md", "USER.md", "MEMORY.md", "IDENTITY.md")
        assert all((partner_root / name).is_file() for name in names)

        client.headers["Authorization"] = visitor_key
        client.headers["SAGE-AGENT-ID"] = agent
        assert "RUN_FINISHED" in post(client, base, "fresh", tenant="two").text
        fresh_root = host.paths.workspace_path("two", agent)
        assert not any((fresh_root / name).exists() for name in names)
        reset = client.put(
            base,
            headers=owner,
            json={
                **body,
                "sandbox": {
                    "claw_mode": True,
                    "read_dirs": None,
                    "write_dirs": None,
                },
            },
        )
        assert reset.json()["data"]["sandbox"] == {"network": "none"}
