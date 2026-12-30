"""Expire tool payloads independently of model evidence and session history."""

import json

from sqlalchemy import bindparam, delete, select, update

from sagents.v2.runtime.observability.performance.aggregation import timestamp
from .orm import logs

_DAY = 86400
_DETAIL_DAYS = {"tool.call.completed": 1, "tool.call.failed": 7, "tool.call.interrupted": 7}


def tool_deadline(record):
    days = _DETAIL_DAYS.get(record.get("event"))
    if not days:
        return 0
    try:
        observed = timestamp(record.get("timestamp"))
    except (ValueError, TypeError, AttributeError, OverflowError):
        return 0
    if not observed:
        return 0
    attrs = record.get("attributes")
    if not isinstance(attrs, dict) or not ("arguments" in attrs or "execution_result" in attrs):
        days = 30
    return observed + days * _DAY


def expire_tool_details(record, now):
    deadline = tool_deadline(record)
    if deadline and deadline <= now:
        attrs = record.get("attributes")
        if isinstance(attrs, dict) and ("arguments" in attrs or "execution_result" in attrs):
            attrs.pop("arguments", None)
            attrs.pop("execution_result", None)
            attrs["evidence_expired"] = True
            return True
    return False


async def prune_tool_logs(db, now):
    # Called under the shared retention lock. Separate quotas prevent a backlog
    # of pre-upgrade rows from delaying newly expired records.
    processed = 0
    expiry = logs.c.tool_expires_at
    # MySQL filesorts the entire legacy payload set if the NULL column
    # appears in ORDER BY. Its secondary index already carries the primary id.
    for condition, ordering in (
        (expiry.between(1, now), (expiry, logs.c.id)),
        (expiry.is_(None), (logs.c.id,)),
    ):
        query = select(logs.c.id, logs.c.payload).where(condition).order_by(*ordering).limit(256)
        stream = await db.stream(query.execution_options(yield_per=1))
        deadlines, summaries, expired, unrelated = [], [], [], []
        size = 0
        try:
            async for key, payload in stream:
                processed += 1
                size += len(payload)
                try:
                    record = json.loads(payload)
                    changed = expire_tool_details(record, now)
                    at = tool_deadline(record)
                except (ValueError, TypeError, AttributeError, RecursionError):
                    # Preserve malformed legacy records without blocking the queue.
                    at, changed = 0, False
                if not at:
                    unrelated.append(key)
                elif at <= now:
                    expired.append(key)
                elif changed:
                    summaries.append({"log_id": key, "at": at, "summary": json.dumps(record, ensure_ascii=False)})
                else:
                    deadlines.append({"log_id": key, "at": at})
                if size >= 4 * 1024 * 1024:
                    break
        finally:
            await stream.close()
        # Rows can also disappear through the per-run cap during this pass.
        statement = update(logs).where(logs.c.id == bindparam("log_id")).values(tool_expires_at=bindparam("at"))
        if unrelated:
            await db.execute(update(logs).where(logs.c.id.in_(unrelated)).values(tool_expires_at=0))
        if deadlines:
            await db.execute(statement, deadlines)
        if summaries:
            await db.execute(statement.values(payload=bindparam("summary")), summaries)
        if expired:
            await db.execute(delete(logs).where(logs.c.id.in_(expired)))
    return processed
