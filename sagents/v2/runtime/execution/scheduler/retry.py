"""Classify scheduler infrastructure failures, never permission to replay a Run."""

from __future__ import annotations

import errno
import socket
import ssl

from sagents.v2.contracts.errors import ErrorCategory, SageV2Error
from sagents.v2.runtime.distributed.redis_coordination import is_redis_transport_error
from sagents.v2.runtime.execution.ownership import is_lease_loss

# MySQL server and client error numbers. Do not retry every OperationalError:
# bad credentials, unknown databases and schema errors require intervention.
_MYSQL_TRANSIENT = {
    1021,
    1030,
    1040,
    1041,
    1053,
    1114,
    1158,
    1159,
    1160,
    1161,
    1203,
    1205,
    1213,
    1878,
    2002,
    2003,
    2005,
    2006,
    2013,
    2055,
}
_OS_TRANSIENT = {
    None,
    errno.ENOSPC,
    getattr(errno, "EDQUOT", errno.ENOSPC),
    errno.EIO,
    errno.EROFS,
    errno.EAGAIN,
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    errno.EMFILE,
    errno.ENFILE,
}


def infrastructure_failure(error: BaseException) -> str | None:
    """Return a bounded diagnostic label. Never log SQL, Redis commands or credentials."""
    if isinstance(error, BaseExceptionGroup):
        reasons = [infrastructure_failure(e) for e in error.exceptions]
        return reasons[0] if all(reasons) else None
    if isinstance(error, (SageV2Error, PermissionError, ssl.SSLCertVerificationError)):
        return None
    if isinstance(error, (ConnectionError, TimeoutError)):
        return "network"
    if isinstance(error, socket.gaierror):
        return "network" if error.errno == socket.EAI_AGAIN else None
    if isinstance(error, OSError):
        return "io" if error.errno in _OS_TRANSIENT else None
    module = type(error).__module__.split(".")[0]
    if module == "redis":
        from redis import exceptions as redis_errors

        if isinstance(error, Exception) and is_redis_transport_error(error):
            return "redis_connection"
        if isinstance(
            error,
            (
                redis_errors.ReadOnlyError,
                redis_errors.OutOfMemoryError,
                redis_errors.TryAgainError,
                redis_errors.ClusterDownError,
            ),
        ):
            return "redis_unavailable"
        if isinstance(error, redis_errors.ResponseError):
            # redis-py annotates EXEC errors with the command and, in some
            # versions, repr(exception.args). Only match the server reply.
            reply = str(error)
            if reply.startswith("Command #"):
                reply = reply.rpartition("of pipeline caused error: ")[2].lstrip(
                    "(' \""
                )
            if (
                reply.startswith(
                    (
                        "MISCONF ",
                        "READONLY ",
                        "OOM ",
                        "LOADING ",
                        "TRYAGAIN ",
                        "CLUSTERDOWN ",
                        "MASTERDOWN ",
                    )
                )
                or reply == "MISCONF"
            ):
                return "redis_write_rejected"
        return None
    if module in {"pymysql", "aiomysql", "asyncmy", "MySQLdb", "mysql"}:
        code = getattr(error, "errno", None) or (error.args[0] if error.args else None)
        if code == 1030 and not any(
            token in str(error).lower()
            for token in ("errno 28", "error 28 ", "no space left on device")
        ):
            return None
        return "mysql" if isinstance(code, int) and code in _MYSQL_TRANSIENT else None
    if module == "sqlalchemy":
        if (
            getattr(error, "connection_invalidated", False)
            or type(error).__name__ == "TimeoutError"
        ):
            return "database_connection"
        original = getattr(error, "orig", None)
        if isinstance(original, BaseException):
            return infrastructure_failure(original)
    if module in {"psycopg", "asyncpg", "psycopg_pool"}:
        state = getattr(error, "sqlstate", None) or ""
        if state.startswith("08") or state in {
            "40001",
            "40P01",
            "53100",
            "53300",
            "57P01",
            "57P02",
            "57P03",
        }:
            return "postgres"
    return None


def scheduler_retry_reason(error: Exception) -> str | None:
    if isinstance(error, SageV2Error):
        # Failed local persistence closes the queue. Retrying the same instance
        # cannot repair it. A rejected fence is never a transport failure.
        if is_lease_loss(error) or error.info.code in {
            "scheduler.persistence_failed",
            "scheduler.closed",
        }:
            return None
        if error.info.category in {
            ErrorCategory.AUTHENTICATION,
            ErrorCategory.AUTHORIZATION,
            ErrorCategory.POLICY_DENIED,
            ErrorCategory.CORRUPT_STATE,
            ErrorCategory.UNSUPPORTED_SCHEMA,
            ErrorCategory.UNCERTAIN_SIDE_EFFECT,
        }:
            return None
        return "scheduler" if error.info.retryable else None
    return infrastructure_failure(error)


def retry_delay(attempt: int) -> float:
    return min(0.1 * 2 ** min(attempt - 1, 6), 5.0)
