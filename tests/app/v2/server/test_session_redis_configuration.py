
from typing import cast

from sagents.v2.package.manifest.runtime import CapabilitySelection
import pytest

from app.v2.server.config.manifest import server_v2_manifest
from app.v2.server.config.settings import ServerSettings
from sagents.v2.runtime.extensions.official import builtin_extension_registry
from tests.app.v2.server.conftest import make_settings


def test_redis_session_selection_uses_existing_mysql_tables(tmp_path):
    settings = make_settings(tmp_path, mysql_url="mysql://localhost/sage", redis_url="redis://localhost/1")
    selected = server_v2_manifest(settings).runtime.capabilities["session.store"]
    assert cast(CapabilitySelection, selected).plugin == "sage.session.redis-mysql"
    assert cast(CapabilitySelection, selected).config == {"dsn": settings.mysql_url, "table_prefix": "", "redis_url": settings.redis_url}
    descriptor = builtin_extension_registry().get(cast(CapabilitySelection, selected).plugin).descriptor
    assert descriptor.config_schema["required"] == ["dsn", "redis_url"]


def test_mysql_selection_stays_available_without_redis(tmp_path):
    settings = make_settings(tmp_path, mysql_url="mysql://localhost/sage")
    assert cast(CapabilitySelection, server_v2_manifest(settings).runtime.capabilities["session.store"]).plugin == "sage.session.mysql"


@pytest.mark.parametrize("redis_url", [None, "redis://localhost/1"])
@pytest.mark.parametrize("backend", ["mysql", "postgres"])
def test_durable_session_cache_budget_reaches_storage_plugin(tmp_path, monkeypatch, backend, redis_url):
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "tests-only-32-byte-secret-abcdef012345")
    monkeypatch.delenv("SAGE_SERVER_MYSQL_URL", raising=False)
    monkeypatch.delenv("SAGE_SERVER_POSTGRES_URL", raising=False)
    monkeypatch.setenv(f"SAGE_SERVER_{backend.upper()}_URL", f"{backend}://localhost/sage")
    monkeypatch.setenv("SAGE_SERVER_REDIS_URL", redis_url or "")
    monkeypatch.setenv("SAGE_SERVER_SESSION_CACHE_MAX_BYTES", "536870912")
    settings = ServerSettings.from_env(data_root=tmp_path)
    selected = server_v2_manifest(settings).runtime.capabilities["session.store"]
    assert cast(CapabilitySelection, selected).config["max_cached_bytes"] == 536870912


def test_redis_environment_requires_mysql_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("SAGE_SERVER_JWT_SECRET", "tests-only-32-byte-secret-abcdef012345")
    monkeypatch.setenv("SAGE_SERVER_MYSQL_URL", "mysql://localhost/sage")
    monkeypatch.setenv("SAGE_SERVER_REDIS_URL", "redis://localhost/1")
    settings = ServerSettings.from_env(data_root=tmp_path)
    assert settings.redis_url == "redis://localhost/1"
    with pytest.raises(ValueError, match="requires mysql_url"):
        make_settings(tmp_path, redis_url="redis://localhost/1")
