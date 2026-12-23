"""Per-resource reads and transactional delta application for MySQL."""

import asyncio
import os
import json
import uuid
from collections import defaultdict

from sagents.v2.runtime.session.aggregate import _ROW_TYPES
from sagents.v2.runtime.session.journal import SESSION_AGGREGATE_SNAPSHOT_FORMAT
from .._shared.aggregate import _COMPACT_LISTS, _COMPACT_MAPS, _json
from .resource_codec import (
    envelope,
    identity,
    key_for,
    pieces,
    resources,
    split_row,
    unpack,
)


def resource_schema(store):
    return f"""CREATE TABLE IF NOT EXISTS {store._table("session_resources")} (
      session_id VARCHAR(128) NOT NULL, kind VARCHAR(48) CHARACTER SET ascii NOT NULL,
      token CHAR(64) CHARACTER SET ascii NOT NULL, part INT UNSIGNED NOT NULL,
      ordinal BIGINT UNSIGNED NOT NULL, run_id VARCHAR(128),
      flag VARCHAR(12) CHARACTER SET ascii NOT NULL,
      checksum CHAR(64) CHARACTER SET ascii NOT NULL, body MEDIUMBLOB NOT NULL,
      summary JSON,
      PRIMARY KEY(session_id,kind,token,part),
      KEY by_run(session_id,run_id,kind,part), KEY by_flag(session_id,flag,kind,part),
      KEY by_position(session_id,ordinal),
      FOREIGN KEY(session_id) REFERENCES {store._table("sessions")}(session_id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""


def admission(row):
    cmd = row.get("start_command") or {}
    metadata = (cmd.get("config") or {}).get("metadata") or {}
    # Only fields consumed by the Run metadata projection belong in this index.
    fields = ("agent_id", "invocation_mode", "parent_run_id")
    projected = {k: cmd[k] for k in fields if k in cmd}
    selected = {k: metadata[k] for k in ("task_name",) if k in metadata}
    for k in ("server_v2.execution", "server_v2.composition"):
        obj = metadata.get(k)
        if isinstance(obj, dict):
            selected[k] = {p: obj[p] for p in ("agent_id",) if p in obj}
            if isinstance(obj.get("agent"), dict):
                selected[k]["agent"] = {"id": obj["agent"].get("id")}
    projected["config"] = {"metadata": selected}
    return _json(
        {
            **{
                k: row[k]
                for k in (
                    "run_id",
                    "state",
                    "created_at",
                    "concurrency_mode",
                    "accepted_session_revision",
                )
            },
            "start_command": projected,
        }
    )


class ResourceStore:
    _resources_available = False

    @property
    def _resource_mode(self):
        mode = os.getenv("SAGE_V2_MYSQL_RESOURCE_MODE", "legacy")
        if mode not in ("legacy", "shadow", "primary"):
            raise ValueError("Invalid SAGE_V2_MYSQL_RESOURCE_MODE")
        return mode

    async def _resource_status(self, cursor, sid, *, lock=False):
        if not self._resources_available:
            return None
        await cursor.execute(
            f"SELECT r.flag,r.ordinal,s.revision FROM {self._table('session_resources')} r "
            f"JOIN {self._table('sessions')} s ON s.session_id=r.session_id "
            "WHERE r.session_id=%s AND r.kind='manifest' AND r.token='' AND r.part=0"
            + (" FOR UPDATE" if lock else ""),
            (sid,),
        )
        row = await cursor.fetchone()
        if row and row[0] not in ("primary", "shadow"):
            raise ValueError("Invalid Session resource manifest")
        if row and row[1] == row[2]:
            return row[0]
        if row and row[0] == "primary":
            raise ValueError("MySQL resource head mismatch")
        return None

    async def _use_resources(self, cursor, sid):
        # Shadow rows are verified independently. They never authorize or
        # replace an authoritative legacy read before explicit promotion.
        return await self._resource_status(cursor, sid) == "primary"

    async def _resource_get(self, cursor, sid, kind, keys):
        token = key_for(keys)
        await cursor.execute(
            f"SELECT part,checksum,body FROM {self._table('session_resources')} "
            "WHERE session_id=%s AND kind=%s AND token=%s ORDER BY part",
            (sid, kind, token),
        )
        rows = await cursor.fetchall()
        if not rows:
            return None
        actual, value = await asyncio.to_thread(unpack, token, rows)
        if actual != keys:
            raise ValueError("Session resource identity mismatch")
        return value

    async def _resource_rows(self, cursor, sid, *, kinds=None, run_id=None):
        # Composite key pagination bounds the compressed transfer, even across
        # a chunk boundary. Assemble at most one unfinished record per page.
        table = self._table("session_resources")
        where = "session_id=%s AND kind<>'manifest'"
        args = [sid]
        if kinds is not None:
            where += " AND kind IN (" + ",".join(["%s"] * len(kinds)) + ")"
            args.extend(kinds)
        if run_id is not None:
            where += " AND run_id=%s"
            args.append(run_id)
        last = ("", "", 0)
        position = 0
        parts = []
        while True:
            k, t, p = last
            await cursor.execute(
                f"SELECT kind,token,part,ordinal,checksum,body FROM {table} WHERE {where} "
                "AND (kind>%s OR (kind=%s AND (token>%s OR (token=%s AND part>%s)))) "
                "ORDER BY kind,token,part LIMIT 32",
                (*args, k, k, t, t, p),
            )
            rows = await cursor.fetchall()
            for kind, token, part, ordinal, digest, body in rows:
                if parts and (kind, token) != last[:2]:
                    keys, value = await asyncio.to_thread(unpack, last[1], parts)
                    yield last[0], keys, value, position
                    parts = []
                parts.append((part, digest, body))
                last = kind, token, part
                position = ordinal
            if len(rows) < 32:
                break
        if parts:
            keys, value = await asyncio.to_thread(unpack, last[1], parts)
            yield last[0], keys, value, position

    async def _resource_snapshot(self, cursor, sid, *, execution=False, view=None):
        head = await self._resource_get(cursor, sid, "sessions", (sid,))
        if not head or head["session_id"] != sid:
            raise ValueError("Missing resource Session head")
        state = {k: [] for k in _COMPACT_LISTS}
        state.update({k: {} for k in _COMPACT_MAPS})
        state.update(
            sessions=[head], session_format_version=SESSION_AGGREGATE_SNAPSHOT_FORMAT
        )
        sparse = False
        if execution and head.get("owner") is not None:
            await cursor.execute(
                f"SELECT EXISTS(SELECT 1 FROM {self._table('session_resources')} WHERE session_id=%s AND flag='closed') "
                f"AND NOT EXISTS(SELECT 1 FROM {self._table('session_resources')} WHERE session_id=%s AND flag='full')",
                (sid, sid),
            )
            sparse = bool((await cursor.fetchone())[0])
        commands = {}
        positions = {}
        lists = defaultdict(list)

        async def collect(**kwargs):
            async for kind, keys, value, order in self._resource_rows(
                cursor, sid, **kwargs
            ):
                if kind == "commands":
                    commands[keys[0]] = value
                elif kind == "positions":
                    positions[keys[0]] = value
                elif kind in _COMPACT_MAPS:
                    state[kind][keys[0]] = value
                elif kind != "sessions":
                    lists[kind].append((order, value))

        if sparse:
            await cursor.execute(
                f"SELECT run_id FROM {self._table('session_resources')} "
                "WHERE session_id=%s AND flag='active' AND part=0",
                (sid,),
            )
            for (rid,) in await cursor.fetchall():
                await collect(run_id=rid)
        elif view is not None:
            # Legacy ownership derivation may depend on all request contexts.
            # With a recorded owner only load commands for selected Runs.
            await collect(kinds=("runs", "suspensions", "interactions"))
            candidates = [r for _, r in lists["runs"]]
            if head.get("owner") is not None:
                if view.get("latest_only") and candidates:
                    from datetime import datetime

                    candidates = [
                        max(
                            candidates,
                            key=lambda r: (
                                datetime.fromisoformat(r["created_at"]),
                                r["run_id"],
                            ),
                        )
                    ]
                ids = view.get("run_ids")
                candidates = [
                    r
                    for r in candidates
                    if (ids is None or r["run_id"] in ids)
                    and (not view.get("suspended_only") or r["state"] == "suspended")
                ]
            if len(candidates) == len(lists["runs"]):
                await collect(kinds=("commands",))
            else:
                for row in candidates:
                    rid = row["run_id"]
                    commands[rid] = await self._resource_get(
                        cursor, sid, "commands", (rid,)
                    )
                lists["runs"] = [
                    (i, r) for i, r in lists["runs"] if r["run_id"] in commands
                ]
        else:
            await collect()
            head["revision_sequences"] = positions
        for kind, rows in lists.items():
            state[kind] = [row for _, row in sorted(rows, key=lambda pair: pair[0])]
        for row in state["runs"]:
            row.update(commands.pop(row["run_id"]))
        if commands:
            raise ValueError("Orphan Run commands")
        return state, sparse

    async def _put_resources(self, cursor, sid, items):
        table = self._table("session_resources")
        sql = (
            f"INSERT INTO {table} (session_id,kind,token,part,ordinal,run_id,flag,checksum,body,summary) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,UNHEX(%s),%s)"
        )

        def encode():
            for kind, keys, value, position, summary in items:
                for row in pieces(sid, kind, keys, value, position):
                    yield (*row[:-1], row[-1].hex(), summary if row[3] == 0 else None)

        def page(iterator):
            batch = []
            size = 0
            for row in iterator:
                batch.append(row)
                size += len(row[-2])
                if size >= 768 * 1024 or len(batch) >= 256:
                    break
            return batch

        iterator = encode()
        while rows := await asyncio.to_thread(page, iterator):
            await cursor.executemany(sql, rows)

    async def _publish_resources(self, cursor, sid, head, mode):
        await cursor.execute(
            f"INSERT INTO {self._table('session_resources')} "
            "(session_id,kind,token,part,ordinal,flag,checksum,body) VALUES (%s,'manifest','',0,%s,%s,%s,'') AS incoming "
            "ON DUPLICATE KEY UPDATE ordinal=incoming.ordinal,flag=incoming.flag,checksum=incoming.checksum",
            (sid, head["revision"], mode, uuid.uuid4().hex),
        )
        if mode == "primary":
            await cursor.execute(
                f"UPDATE {self._table('sessions')} SET compact_state=%s WHERE session_id=%s",
                (envelope(head), sid),
            )

    async def _replace_resources(self, cursor, sid, compact, mode):
        table = self._table("session_resources")
        await cursor.execute(f"DELETE FROM {table} WHERE session_id=%s", (sid,))
        summaries = await asyncio.to_thread(
            lambda: {r["run_id"]: admission(r) for r in compact["runs"]}
        )
        await self._put_resources(
            cursor,
            sid,
            (
                (kind, keys, value, i, summaries[keys[0]] if kind == "runs" else None)
                for i, (kind, keys, value) in enumerate(resources(compact), 1)
            ),
        )
        await self._publish_resources(cursor, sid, compact["sessions"][0], mode)

    async def _apply_resources(self, cursor, sid, deltas, mode):
        table = self._table("session_resources")
        await cursor.execute(
            f"SELECT MAX(ordinal) FROM {table} WHERE session_id=%s", (sid,)
        )
        (position,) = await cursor.fetchone()
        changes = {}
        patch_runs = set()

        async def existing(kind, keys):
            if (kind, keys) in changes:
                return changes[kind, keys]
            value = await self._resource_get(cursor, sid, kind, keys)
            return value

        for delta in deltas:
            (head,) = delta["upserts"]["sessions"]
            if head["session_id"] != sid:
                raise ValueError("Archive delta Session identity mismatch")
            for number, seq in head["revision_sequences"].items():
                changes["positions", (number,)] = seq
            changes["positions", (str(head["revision"]),)] = head["last_sequence"]
            for op in ("upserts", "patches"):
                for kind, rows in delta[op].items():
                    for row in rows:
                        keys = identity(kind, row)
                        if op == "patches":
                            old = await existing(kind, keys)
                            if old is None:
                                raise ValueError(
                                    "Cannot patch missing Session resource"
                                )
                            if kind == "runs" and (
                                (kind, keys) not in changes or keys in patch_runs
                            ):
                                if "start_command" in row or "request_context" in row:
                                    old.update(
                                        await self._resource_get(
                                            cursor, sid, "commands", keys
                                        )
                                    )
                                    patch_runs.discard(keys)
                                else:
                                    patch_runs.add(keys)
                            row = {**old, **row}
                        elif kind == "runs":
                            patch_runs.discard(keys)
                        changes[kind, keys] = row
            for kind, removed in delta["deletes"].items():
                for keys in removed:
                    changes[kind, tuple(keys)] = None
            for op in ("appends", "replacements", "map_deletes"):
                for kind, values in delta.get(op, {}).items():
                    for rid in values:
                        value = None if op == "map_deletes" else values[rid]
                        if op == "appends":
                            value = (await existing(kind, (rid,)) or []) + value
                        changes[kind, (rid,)] = value
        writes = []
        for (kind, keys), value in changes.items():
            token = key_for(keys)
            await cursor.execute(
                f"SELECT ordinal,summary FROM {table} WHERE session_id=%s AND kind=%s AND token=%s AND part=0",
                (sid, kind, token),
            )
            old = await cursor.fetchone()
            patch_only = kind == "runs" and keys in patch_runs and value is not None
            if old:
                await cursor.execute(
                    f"DELETE FROM {table} WHERE session_id=%s AND token=%s AND kind IN (%s,%s)",
                    (
                        sid,
                        token,
                        kind,
                        "commands" if kind == "runs" and not patch_only else kind,
                    ),
                )
            if value is None:
                continue
            position += 1
            order = old[0] if old else position
            if kind == "sessions":
                value = {**value, "revision_sequences": {}}
            if kind in _ROW_TYPES:
                value = await asyncio.to_thread(
                    lambda: (
                        _ROW_TYPES[kind].model_validate(value).model_dump(mode="json")
                    )
                )
            if patch_only:
                summary = json.loads(old[1])
                summary.update({k: value[k] for k in summary if k != "start_command"})
                value.pop("start_command", None)
                value.pop("request_context", None)
                writes.append((kind, keys, value, order, _json(summary)))
                continue
            for name, key, item in split_row(kind, keys, value):
                writes.append(
                    (
                        name,
                        key,
                        item,
                        order,
                        admission(value) if name == "runs" else None,
                    )
                )
        await self._put_resources(cursor, sid, writes)
        await self._publish_resources(cursor, sid, head, mode)

    async def _clear_legacy_execution(self, cursor, sid):
        await cursor.execute(
            f"DELETE FROM {self._table('derived_state')} WHERE session_id=%s "
            "AND namespace IN ('sage.session.execution-head.v2','sage.session.archived-run.v1')",
            (sid,),
        )

    async def _resource_write_mode(self, cursor, sid, *, new=False):
        mode = await self._resource_status(cursor, sid, lock=True)
        if mode:
            return mode
        if new and self._resource_mode != "legacy":
            return self._resource_mode
        return None

    def _resource_envelope(self, head):
        return envelope(head)
