import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.v2.server.main import create_app
from sagents.v2.testing.plugins import ScriptedModelProvider
from tests.app.v2.server.test_a2a_resume import _step
from tests.app.v2.server.test_external_chat import make_host, setup_agent
from tests.app.v2.server.test_session_messages import _messages


def setup(client):
    owner = {"Authorization": "Bearer " + setup_agent(client)}
    agent = client.headers["SAGE-AGENT-ID"]
    base = "/api/agents/" + agent
    key = client.get("/api/keys", headers=owner).json()["data"][0]["key_id"]
    profiles = {
        "standard": {"mode": "simple", "allowed_key_ids": [key]},
        "async": {"mode": "fibre", "background_delegation": True, "allowed_key_ids": [key]},
    }
    return base, owner, profiles


def post(client, base, rid, name=None, tenant="one", **extra):
    return client.post(base + "/runs", headers={"SAGE-TENANT-ID": tenant}, json={
        "threadId": tenant + "-thread", "runId": rid,
        "messages": [{"id": rid, "role": "user", "content": rid}],
        **({"agentProfile": name} if name else {}), **extra,
    })


def details(client, base, rid, tenant="one"):
    res = client.get(base + "/runs/" + tenant + "-thread/" + rid, headers={"SAGE-TENANT-ID": tenant})
    assert res.status_code == 200, res.text
    return res.json()["data"]["effectiveProfile"]


def test_profile_permissions_replay_and_restart(tmp_path):
    with TestClient(create_app(make_host(tmp_path))) as client:
        base, owner, profiles = setup(client)
        auth = client.headers["Authorization"]
        def save():
            return client.put(base, headers=owner, json={"name": "Root", "run_profiles": profiles})
        profiles["standard"]["background_delegation"] = True
        assert save().status_code == 422
        del profiles["standard"]["background_delegation"]
        profiles["other"] = {"mode": "fibre"}
        saved = save()
        assert saved.status_code == 200, saved.text
        profile_url = base + "/run-profiles"
        stale = client.put(profile_url, headers=owner, json={"expected_versions": {}, "run_profiles": {}})
        assert stale.status_code == 409 and stale.json()["error_detail"] == "agent_profile_version_conflict"
        assert client.put(profile_url, json={"run_profiles": {}}).status_code in (401, 403)
        version = saved.json()["data"]["run_profile_versions"]["async"]
        for name, status, detail in [
            ("missing", 404, "agent_profile_not_found"), ("other", 403, "agent_profile_forbidden")
        ]:
            error = post(client, base, "new", name)
            assert error.status_code == status and error.json()["error_detail"] == detail, error.text
        for source in ["runtimeContext", "forwardedProps"]:
            assert post(client, base, "new", **{source: {"agentProfile": "async"}}).status_code == 422
        assert post(client, base, "new", agentProfile={"mode": "fibre"}).status_code == 422
        assert post(client, base, "new", agentPackage={}).status_code == 422
        assert "RUN_FINISHED" in post(client, base, "new", "async").text
        effective = details(client, base, "new")
        assert effective == {"name": "async", "version": version, "mode": "fibre", "background_delegation": True}
        profiles["async"]["enabled"] = False
        updated = client.put(profile_url, headers=owner, json={
            "expected_versions": saved.json()["data"]["run_profile_versions"], "run_profiles": profiles,
        })
        assert updated.json()["data"]["run_profile_versions"]["async"] != version
        assert saved.json()["data"]["package_ref"] == updated.json()["data"]["package_ref"]
        assert post(client, base, "another", "async").json()["error_detail"] == "agent_profile_disabled"
        conflict = post(client, base, "new", "standard")
        assert conflict.status_code == 409 and conflict.json()["error_detail"] == "agent_profile_conflict"
        assert "RUN_FINISHED" in post(client, base, "new", "async").text
        assert "RUN_FINISHED" in post(client, base, "legacy").text
        assert details(client, base, "legacy")["name"] is None
        assert post(client, base, "legacy", "async").status_code == 409
        other = client.post("/api/keys", headers=owner, json={"agent_id": base.split("/")[-1]}).json()["data"]
        client.headers["Authorization"] = "Bearer " + other["api_key"]
        assert post(client, base, "private", "standard").status_code == 403
        assert post(client, base, "new", "async").status_code == 403
    with TestClient(create_app(make_host(tmp_path))) as client:
        client.headers["Authorization"] = auth
        assert details(client, base, "new") == effective
        assert "RUN_FINISHED" in post(client, base, "new", "async").text
        assert post(client, base, "another", "async").status_code == 409
        messages = client.get(base + "/sessions/one-thread/messages", headers={"SAGE-TENANT-ID": "one"})
        assert [m["run_id"] for m in messages.json()["data"]["messages"]] == ["new", "legacy"]


@pytest.mark.parametrize("names,interrupt", [([], False), (["alpha", "beta", "gamma"], False), (["alpha", "beta", "gamma"], True)])
def test_concurrent_profiles_and_background_switch(tmp_path, names, interrupt):
    from tests.app.v2.server.conftest import make_test_service
    release = threading.Event()
    started = threading.Event()
    seen = {}
    notices = []
    reporting = threading.Event()
    finish_report = threading.Event()
    workers = []

    class Model(ScriptedModelProvider):
        async def _claim_step(self, request):
            cmd = await host.application.runtime.session_store.get_start_command(request.run_id)
            assert cmd.config.execution_snapshot.policy["network"]["mode"] == "public_only"
            if cmd.background_of_run_id:
                workers.append(request.run_id)
                started.set()
                async with asyncio.timeout(20):
                    while not release.is_set():
                        await asyncio.sleep(.025)
                return _step(5, "账面47件，实盘44件，盘亏3件")
            if cmd.background_delivery_of:
                assert set(cmd.config.enabled_skills) == set(names)
                notices.append(request)
                if interrupt and len(notices) == 1:
                    reporting.set()
                    async with asyncio.timeout(15):
                        while not finish_report.is_set():
                            await asyncio.sleep(.025)
                    return _step(6, "discard this reply")
                return _step(6, "库存盘亏3件")
            rid = cmd.config.metadata["server_v2.external.run_id"]
            if rid == "inventory":
                assert set(cmd.config.enabled_skills) == set(names)
            seen[rid] = request
            if rid in ("inventory", "check-file") and not any(
                m.tool_call_id == "call-8" for m in request.messages
            ):
                return _step(8, "", "file_read", {"file_path": "test.txt"})
            if rid == "inventory":
                if any(m.tool_call_id == "call-2" for m in request.messages):
                    return _step(3, "Submitted")
                return _step(2, "", "sys_submit_background_tasks", {
                    "tasks": [{"agent_id": worker, "content": "核对库存", "task_name": "库存"}],
                })
            return _step(4, "43" if rid.startswith("17") else "hello")

    host = make_test_service(tmp_path, model_provider=Model(()))
    with TestClient(create_app(host)) as client:
        base, owner, profiles = setup(client)
        for name in names:
            created = client.post("/api/skills", headers=owner, json={
                "name": name, "content": f"---\nname: {name}\ndescription: Guide\n---\nBody",
            })
            assert created.status_code == 200, created.text
        worker = client.post("/api/agents", headers=owner, json={"name": "Worker", "tools": [], "sandbox": {"network": "unrestricted"}}).json()["data"]["id"]
        body = {"name": "Root", "available_sub_agent_ids": [worker], "tools": ["file_read"],
                "sandbox": {"network": "public_only"}, "skill_bindings": {"names": names},
                "tool_approval": {"default": "auto_approve"}, "run_profiles": profiles}
        saved = client.put(base, headers=owner, json=body)
        assert saved.status_code == 200, saved.text
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(post, client, base, "private-one", "standard")
            second = pool.submit(post, client, base, "private-two", "async", "two")
            for result in [first.result(), second.result()]:
                assert "RUN_FINISHED" in result.text, result.text
        agent = base.split("/")[-1]
        root = host.paths.workspace_path("one", agent)
        (root / "test.txt").write_text("preserved")
        assert not (host.paths.workspace_path("two", agent) / "test.txt").exists()
        assert details(client, base, "private-two", "two")["mode"] == "fibre"
        detail = client.get(base + "/runs/two-thread/private-two", headers={"SAGE-TENANT-ID": "two"})
        assert detail.json()["data"]["sandboxNetwork"] == {
            "requested": "public_only", "serverCeiling": "unrestricted", "effective": "public_only",
        }
        try:
            submitted = post(client, base, "inventory", "async")
            assert "RUN_FINISHED" in submitted.text, submitted.text
            assert started.wait(5)
            assert "preserved" in str(seen["inventory"].messages)
            profiles["async"]["enabled"] = False
            assert client.put(base, headers=owner, json=body).status_code == 200
            question = "17-plus-26"
            prompt = [{"id": question, "role": "user", "content": "17 加 26，只回复数字"}]
            if interrupt:
                release.set()
                assert reporting.wait(8)
                assert post(client, base, question, "standard", messages=prompt).status_code == 409
            reply = post(client, base, question, "standard", messages=prompt, interruptExisting=interrupt)
            assert reply.status_code == 200 and "43" in reply.text, reply.text
            assert "background_task_notification" not in str(seen[question].messages)
            assert "private-one" in str(seen[question].messages)
            assert "private-two" not in str(seen[question].messages)
            assert (root / "test.txt").read_text() == "preserved"
            for rid in ("private-one", question, "inventory", "private-two"):
                tools = {t.name for t in seen[rid].tools}
                if rid in ("inventory", "private-two"):
                    assert "sys_submit_background_tasks" in tools
                else:
                    assert not any("background" in t or "delegate" in t or "spawn_agent" in t for t in tools)
        finally:
            release.set()
            finish_report.set()
        url = base + "/sessions/one-thread/messages/stream?follow=false"
        headers = {"SAGE-TENANT-ID": "one"}
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            messages = _messages(client.get(url + "&after_sequence=0", headers=headers))
            if messages and messages[-1][1].get("origin_run_id") == "inventory":
                break
            time.sleep(.1)
        assert len(workers) == 1
        assert len(notices) == (2 if interrupt else 1)
        assert all({t.name for t in n.tools} == {t.name for t in seen["inventory"].tools} for n in notices)
        assert sum(bool(m.metadata.get("background_delivery_of")) for m in notices[-1].messages) == 1
        assert "盘亏3件" in str(notices[-1].messages[-1].content)
        assert "17 加 26" in str(notices[-1].messages[-3].content)
        assert "17 加 26" not in str(notices[-1].messages[-1].content)
        assert not any(a.package_id == agent for a in host.application.loaded_agents)
        assert "43" in str(notices[-1].messages[-2].content)
        assert [m["content"][0]["text"] for _, m in messages] == ["hello", "Submitted", "43", "库存盘亏3件"]
        assert _messages(client.get(url, headers={**headers, "Last-Event-ID": messages[-2][0]})) == messages[-1:]
        assert client.get(base, headers=owner).json()["data"]["agent_mode"] == "simple"
        assert "RUN_FINISHED" in post(client, base, "check-file", "standard").text
        assert "preserved" in str(seen["check-file"].messages)
        assert "库存盘亏3件" in str(seen["check-file"].messages)
        assert "background_task_notification" not in str(seen["check-file"].messages)


def test_concurrent_replay_and_revocation(tmp_path):
    from tests.app.v2.server.conftest import make_test_service

    calls = []
    entered = threading.Event()
    unblock = threading.Event()

    class Pending(ScriptedModelProvider):
        async def _claim_step(self, request):
            calls.append(request.run_id)
            entered.set()
            async with asyncio.timeout(10):
                while not unblock.is_set():
                    await asyncio.sleep(.025)
            return _step(1, "once")

    host = make_test_service(tmp_path, model_provider=Pending(()))
    with TestClient(create_app(host)) as client:
        base, owner, profiles = setup(client)
        assert client.put(base + "/run-profiles", headers=owner, json={"run_profiles": profiles}).status_code == 200
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(post, client, base, "same", "async")
            try:
                assert entered.wait(5)
                retry = pool.submit(post, client, base, "same", "async")
                assert post(client, base, "same", "standard").status_code == 409
            finally:
                unblock.set()
            for response in [first.result(), retry.result()]:
                assert "RUN_FINISHED" in response.text and "once" in response.text
        assert len(calls) == 1
        key_id = profiles["async"]["allowed_key_ids"][0]
        assert client.delete("/api/keys/" + key_id, headers=owner).status_code == 200
        assert post(client, base, "same", "async").status_code in (401, 403)
        assert post(client, base, "different", "async").status_code in (401, 403)
        assert len(calls) == 1


def test_profile_rejects_incompatible_entrypoints():
    from types import SimpleNamespace
    import pytest
    from app.v2.server.catalog.run_profiles import validate_entrypoint
    from sagents.v2.contracts.errors import SageV2Error
    from sagents.v2.package.manifest.agents import AgentEntrypoint

    for entry in (AgentEntrypoint(type="flow", flow="review"), AgentEntrypoint(loop="custom")):
        with pytest.raises(SageV2Error) as error:
            validate_entrypoint(SimpleNamespace(entrypoint=entry))
        assert error.value.info.metadata["detail"] == "agent_profile_incompatible"


def test_interrupt_running_chat_and_replay_without_cancelling_newer_run(tmp_path):
    from tests.app.v2.server.conftest import make_test_service

    entered = threading.Event()
    finish = threading.Event()
    calls = []

    class Model(ScriptedModelProvider):
        async def _claim_step(self, request):
            calls.append(request.run_id)
            if len(calls) == 2:
                entered.set()
                async with asyncio.timeout(15):
                    while not finish.is_set():
                        await asyncio.sleep(.025)
                return _step(2, "obsolete")
            return _step(1, "visible")

    host = make_test_service(tmp_path, model_provider=Model(()))
    with TestClient(create_app(host)) as client, ThreadPoolExecutor(max_workers=2) as pool:
        base, owner, profiles = setup(client)
        assert client.put(base + "/run-profiles", headers=owner, json={"run_profiles": profiles}).status_code == 200
        assert "visible" in post(client, base, "initial", "standard").text
        old = pool.submit(post, client, base, "slow", "standard")
        try:
            assert entered.wait(5)
            assert "visible" in post(client, base, "initial", "standard", interruptExisting=True).text
            assert post(client, base, "no", "missing", interruptExisting=True).status_code == 404
            assert post(client, base, "no", "standard", interruptExisting="false").status_code == 422
            assert post(client, base, "no", "standard", forwardedProps={"interruptExisting": True}).status_code == 409
            reply = post(client, base, "next", "standard", interrupt_existing=True)
            assert reply.status_code == 200 and "visible" in reply.text
        finally:
            finish.set()
        assert "obsolete" not in old.result(timeout=5).text
        assert len(calls) == 3
