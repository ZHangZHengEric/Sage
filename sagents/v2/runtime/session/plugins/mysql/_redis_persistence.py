"""MySQL archive selection for the shared Redis persistence protocol."""
import asyncio

from .._shared.redis_persistence import RedisSessionPersistence
from .distributed_archive import DistributedMysqlSessionArchive
from .state import _MysqlSessionState, parse_mysql_dsn


class _RedisMysqlPersistence(RedisSessionPersistence, _MysqlSessionState):
    redis_plugin_id = "sage.session.redis-mysql"
    format_version = "sage.session.redis-mysql/v2"
    archive_backend = "mysql"
    _archive_type = DistributedMysqlSessionArchive

    @staticmethod
    def _archive_identity(dsn):
        identity = parse_mysql_dsn(dsn)
        identity.pop("password")
        return identity

    async def _archive_loop(self):
        if not self._archive_base_writes_enabled() or not isinstance(self._archive, DistributedMysqlSessionArchive):
            return await super()._archive_loop()
        maintenance = asyncio.create_task(self._archive.maintain_segments())
        try:
            await super()._archive_loop()
        finally:
            maintenance.cancel()
            await asyncio.gather(maintenance, return_exceptions=True)
