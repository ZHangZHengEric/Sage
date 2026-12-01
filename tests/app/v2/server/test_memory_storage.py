"""Server memory keeps its existing SQLite files after backend retirement."""

from dataclasses import fields

from app.v2.server.config.manifest import server_v2_manifest
from app.v2.server.config.settings import ServerSettings
from tests.app.v2.server.conftest import make_settings


def test_server_memory_uses_original_sqlite_paths(tmp_path):
    runtime = server_v2_manifest(make_settings(tmp_path)).runtime
    memory = runtime.selections("memory.provider")[0]
    history = runtime.selections("session-memory.provider")[0]
    assert memory.plugin == "sage.memory.filesystem-bm25"
    assert memory.config["root"] == str(tmp_path / "runtime/memory")
    assert history.plugin == "sage.session-memory.sqlite-bm25"
    assert history.config["root"] == str(tmp_path / "runtime/session-memory")
    assert runtime.selections("memory.recall-query")[0].plugin == "sage.memory.recall-query.llm"


def test_remote_memory_backend_settings_are_removed():
    assert not {"libsql_url", "libsql_auth_token"} & {field.name for field in fields(ServerSettings)}
