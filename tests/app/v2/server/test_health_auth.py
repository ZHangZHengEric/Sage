from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from app.v2.server.database.client import Database
    from app.v2.server.packages.management import ServerAgentManagement
    from app.v2.server.packages.queries import ServerPackageQueries
    from app.v2.server.runtime.models import ServerModelClients

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.v2.server.config.settings import DEFAULT_JWT_SECRET, ServerSettings
from app.v2.server.main import create_app, main
from app.v2.server.identity.repository import DatabaseUserStore
from tests.app.v2.server.conftest import make_test_service, register_and_login


def test_default_jwt_secret_meets_hmac_minimum():
    assert len(DEFAULT_JWT_SECRET.encode()) >= 32


def test_server_host_requires_database(tmp_path: Path):
    from app.v2.server.bootstrap import ServerHost
    from tests.app.v2.server.conftest import make_settings

    with pytest.raises(RuntimeError, match="database is required"):
        ServerHost(make_settings(tmp_path), database=cast('Database', None))


@pytest.mark.asyncio
async def test_start_cleans_up_if_package_management_setup_fails(
    tmp_path: Path, monkeypatch
):
    from app.v2.server.packages.management import ServerAgentManagement

    service = make_test_service(tmp_path)

    def fail_management_setup(self, *args, **kwargs):
        raise RuntimeError("package management setup failed")

    monkeypatch.setattr(ServerAgentManagement, "__init__", fail_management_setup)

    with pytest.raises(RuntimeError, match="package management setup failed"):
        await service.start()

    with pytest.raises(RuntimeError, match="not started"):
        _ = service.application
    assert service.agent_management is None
    assert service.execution.model_pool is None
    await service.close()


@pytest.mark.asyncio
async def test_host_and_managed_agents_share_run_limits(tmp_path: Path):
    from app.v2.server.packages.repository import DatabasePackageStore

    service = make_test_service(
        tmp_path,
        max_concurrent_runs=3,
        max_concurrent_runs_per_user=2,
        max_pending_runs=5,
    )
    await service.start()
    try:
        management = service.agent_management
        assert isinstance(cast('ServerAgentManagement', management).store, DatabasePackageStore)
        scheduler = service.application.service("execution.scheduler")
        assert cast('ServerAgentManagement', management).queries.model_budget is service.application.service("execution.model-budget") is service.execution.model_budget
        assert scheduler in cast('ServerPackageQueries', service.package_queries).run_quota.members
        assert cast('ServerPackageQueries', service.package_queries).capacity_snapshot(cast('ServerAgentManagement', management).capacity())[
            "runs"
        ] == {
            "active": 0,
            "pending": 0,
            "max_active": 3,
            "max_per_user": 2,
            "max_pending": 5,
        }
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_host_explicitly_uses_database_package_store(tmp_path: Path):
    from app.v2.server.bootstrap import ServerHost
    from app.v2.server.database import Database, DatabaseSettings
    from app.v2.server.packages.repository import DatabasePackageStore
    from tests.app.v2.server.conftest import make_settings

    database = Database(DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/host.db"))
    await database.start()
    service = ServerHost(make_settings(tmp_path), database=database)
    try:
        await service.start()
        assert isinstance(cast('ServerAgentManagement', service.agent_management).store, DatabasePackageStore)
    finally:
        await service.close()
        await database.stop()


@pytest.mark.asyncio
async def test_application_closes_host_scheduler_before_model_pool(
    tmp_path: Path, monkeypatch
):
    service = make_test_service(tmp_path)
    await service.start()
    scheduler = service.application.service("execution.scheduler")
    models = service.execution.model_pool
    closed = []
    close_scheduler = scheduler.close
    close_models = cast('ServerModelClients', models).close

    async def record_scheduler_close():
        closed.append("scheduler")
        await close_scheduler()

    async def record_model_close():
        closed.append("models")
        await close_models()

    monkeypatch.setattr(scheduler, "close", record_scheduler_close)
    monkeypatch.setattr(models, "close", record_model_close)
    try:
        await service.application.close()
        assert closed == ["scheduler", "models"]
    finally:
        await service.close()


def test_from_env_requires_mysql(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SAGE_SERVER_MYSQL_URL", raising=False)
    with pytest.raises(ValueError, match="MYSQL"):
        ServerSettings.from_env(data_root=tmp_path)
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "tests-only-32-byte-secret-abcdef012345")
    monkeypatch.setenv("SAGE_SERVER_MYSQL_URL", "mysql://sage@127.0.0.1/sage")
    assert ServerSettings.from_env(data_root=tmp_path).mysql_url


def test_settings_read_mysql_jaeger_from_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "tests-only-32-byte-secret-abcdef012345")
    monkeypatch.setenv("SAGE_SERVER_MYSQL_URL", "mysql://sage@127.0.0.1/sage")
    monkeypatch.setenv("SAGE_SERVER_JAEGER_URL", "http://sage-jaeger:4317")
    monkeypatch.setenv("SAGE_SERVER_JAEGER_PUBLIC_URL", "http://127.0.0.1:16686/jaeger")
    monkeypatch.setenv("SAGE_SERVER_LOG_LEVEL", "warning")
    monkeypatch.setenv("SAGE_SERVER_LOG_FORMAT", "json")
    settings = ServerSettings.from_env(data_root=tmp_path)
    assert settings.mysql_url == "mysql://sage@127.0.0.1/sage"
    assert settings.database_url() == "mysql+aiomysql://sage@127.0.0.1/sage"
    assert settings.jaeger_url == "http://sage-jaeger:4317"
    assert settings.jaeger_public_url == "http://127.0.0.1:16686/jaeger"
    assert settings.log_level == "warning"
    assert settings.log_format == "json"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SAGE_SERVER_LOG_LEVEL", "verbose"),
        ("SAGE_SERVER_LOG_FORMAT", "yaml"),
    ],
)
def test_settings_reject_invalid_logging_choices(
    tmp_path: Path, monkeypatch, name, value
):
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "tests-only-32-byte-secret-abcdef012345")
    monkeypatch.setenv("SAGE_SERVER_MYSQL_URL", "mysql://sage@127.0.0.1/sage")
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=name):
        ServerSettings.from_env(data_root=tmp_path)


@pytest.fixture
def server_configs(monkeypatch):
    configs = []

    def capture_run(server):
        configs.append(server.config)
        server.started = True

    monkeypatch.setattr("app.v2.server.main.SageServer.run", capture_run)
    return configs


def test_main_preserves_server_logging_configuration(monkeypatch, tmp_path: Path, server_configs):
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "tests-only-32-byte-secret-abcdef012345")
    monkeypatch.setenv("SAGE_SERVER_MYSQL_URL", "mysql://sage@127.0.0.1/sage")
    monkeypatch.setenv("SAGE_SERVER_LOG_LEVEL", "warning")
    monkeypatch.setattr("app.v2.server.main.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.v2.server.main.create_app", lambda service: object())

    assert (
        main(["--data-root", str(tmp_path), "--host", "0.0.0.0", "--port", "9001"]) == 0
    )
    config, = server_configs
    assert config.host == "0.0.0.0"
    assert config.port == 9001
    assert config.log_level == "warning"
    assert config.log_config is None
    assert config.timeout_graceful_shutdown == 15


def test_main_loads_dotenv_from_package_root(tmp_path: Path, monkeypatch, server_configs):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            (
                "SAGE_SERVER_MYSQL_URL=mysql://sage@127.0.0.1/sage",
                "SAGE_SERVER_LANGUAGE=en",
                "",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "tests-only-32-byte-secret-abcdef012345")
    monkeypatch.setenv("SAGE_SERVER_MYSQL_URL", "temporary")
    monkeypatch.delenv("SAGE_SERVER_MYSQL_URL")
    monkeypatch.setattr("app.v2.server.main.__file__", str(tmp_path / "main.py"))
    captured = {}
    monkeypatch.setattr(
        "app.v2.server.main.create_app",
        lambda service: captured.setdefault("settings", service.settings),
    )

    monkeypatch.setenv("SAGE_SERVER_LANGUAGE", "temporary")
    monkeypatch.delenv("SAGE_SERVER_LANGUAGE")
    assert main(["--data-root", str(tmp_path)]) == 0
    assert captured["settings"].mysql_url == "mysql://sage@127.0.0.1/sage"
    assert captured["settings"].language == "en"


def test_health(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["protocol"] == "ag-ui"
    assert payload["status"] == "ok"
    assert payload["trace_enabled"] is False
    assert response.json()["request_id"]
    assert response.headers["x-request-id"] == response.json()["request_id"]
    assert client.get("/livez").status_code == 200
    assert client.get("/readyz").status_code == 200


def test_readiness_tracks_dispatcher(client: TestClient, service, monkeypatch):
    dispatcher = service.application.service("execution.dispatcher")
    monkeypatch.setattr(type(dispatcher), "ready", property(lambda _: False))
    assert client.get("/health").status_code == 200
    assert client.get("/readyz").status_code == 503


def test_request_id_echoes_incoming_header(client: TestClient):
    response = client.get("/health", headers={"X-Request-ID": "req-test-12"})
    assert response.status_code == 200
    assert response.json()["request_id"] == "req-test-12"
    assert response.headers["x-request-id"] == "req-test-12"


def test_error_envelope_includes_request_id(client: TestClient):
    response = client.get("/api/threads")
    assert response.status_code == 401
    payload = response.json()
    assert payload["code"] == 401
    assert payload["data"] is None
    assert payload["request_id"]
    assert response.headers["x-request-id"] == payload["request_id"]


def test_validation_uses_server_v2_envelope(client: TestClient):
    response = client.post("/api/auth/login", json={})
    assert response.status_code == 422
    payload = response.json()
    assert payload["code"] == 422
    assert payload["message"] == "invalid request"
    assert payload["data"] is None
    assert payload["request_id"]


def test_register_login_and_session(client: TestClient):
    token = register_and_login(client)
    session = client.get(
        "/api/auth/session",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert session.status_code == 200
    assert session.json()["data"]["username"] == "alice"
    assert session.json()["data"]["role"] == "user"


def test_login_sets_session_cookie(client: TestClient):
    register_and_login(client)
    login = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "secret1"},
    )
    token = login.json()["data"]["access_token"]
    assert login.cookies.get("sage_server_v2") == token
    logout = client.post("/api/auth/logout", headers={"X-CSRF-Token": client.cookies.get("sage_server_v2_csrf")})
    assert logout.status_code == 200


def test_create_app_wires_mysql(tmp_path: Path, monkeypatch, server_configs):
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "tests-only-32-byte-secret-abcdef012345")
    monkeypatch.setenv(
        "SAGE_SERVER_MYSQL_URL", "mysql://root:sage@127.0.0.1:3306/sage_v2"
    )
    monkeypatch.delenv("SAGE_SERVER_JAEGER_URL", raising=False)
    assert main(["--data-root", str(tmp_path)]) == 0
    app = server_configs[0].app
    runtime = app.state.service
    assert runtime.database is not None
    assert runtime.database.name == "database"
    assert runtime.settings.jaeger_url is None
    assert isinstance(runtime.users, DatabaseUserStore)
    assert app.state.service.database is runtime.database


def test_jaeger_routes_absent_without_url(client: TestClient):
    spec = client.get("/openapi.json").json()
    assert "/api/observability/jaeger" not in spec["paths"]
    assert "/api/observability/jaeger/auth" not in spec["paths"]


def test_jaeger_auth_requires_admin(tmp_path: Path):
    service = make_test_service(tmp_path, jaeger_url="http://127.0.0.1:4317")
    with TestClient(create_app(service=service)) as client:
        assert client.get("/api/observability/jaeger/auth").status_code == 401
        token = register_and_login(client)
        denied = client.get(
            "/api/observability/jaeger/auth",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert denied.status_code == 403
        admin = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "admin12345"},
        )
        allowed = client.get(
            "/api/observability/jaeger/auth",
            headers={"Authorization": f"Bearer {admin.json()['data']['access_token']}"},
        )
        assert allowed.status_code == 204
        cookie_only = client.get("/api/observability/jaeger/auth")
        assert cookie_only.status_code == 204
        redirect = client.get("/api/observability/jaeger", follow_redirects=False)
        assert redirect.status_code == 307
        assert redirect.headers["location"].startswith("http://127.0.0.1:16686/jaeger")


def test_protected_routes_require_auth(client: TestClient):
    assert client.get("/api/threads").status_code == 401
    assert client.get("/api/models").status_code == 401


def test_openapi_documents_response_models(client: TestClient):
    spec = client.get("/openapi.json").json()
    schemas = spec["components"]["schemas"]
    assert "UserPublic" in schemas
    assert "TokenPayload" in schemas
    assert "ModelPublic" in schemas
    assert "ErrorBody" in schemas
    login = spec["paths"]["/api/auth/login"]["post"]
    assert "200" in login["responses"]
    agent = spec["paths"]["/api/agent"]["post"]["responses"]["200"]
    assert "text/event-stream" in agent["content"]


def test_health_tracks_real_claim_outage_and_recovery(client, service, monkeypatch):
    import threading
    import time

    from redis.exceptions import ResponseError

    dispatcher = service.application.service("execution.dispatcher")
    scheduler = dispatcher.scheduler
    claim = scheduler.claim
    restored = threading.Event()

    async def rejecting(*args, **kwargs):
        if not restored.is_set():
            raise ResponseError("MISCONF private-redis-host")
        return await claim(*args, **kwargs)

    def wait_for_state(state):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            response = client.get("/readyz")
            if response.json()["scheduler"]["state"] == state:
                return response
            time.sleep(0.05)
        pytest.fail(f"did not reach scheduler state {state}")

    assert client.get("/readyz").status_code == 200
    monkeypatch.setattr(scheduler, "claim", rejecting)
    try:
        response = wait_for_state("retrying")
        assert response.status_code == 503
        assert response.json()["scheduler"]["claim_reason"] == "redis_write_rejected"
        assert "private-redis-host" not in response.text
        assert client.get("/livez").status_code == 200
        metrics = client.get("/metrics").text
        assert 'scheduler_state{state="retrying"} 1.0' in metrics
        assert "private-redis-host" not in metrics
    finally:
        restored.set()
    response = wait_for_state("ready")
    assert response.status_code == 200
    assert response.json()["scheduler"]["claim_recoveries"] >= 1
    metrics = client.get("/metrics").text
    assert 'scheduler_state{state="retrying"} 0.0' in metrics
    assert 'scheduler_state{state="ready"} 1.0' in metrics
