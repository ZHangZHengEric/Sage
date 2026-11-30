"""Session-owned immutable attachments and portable session backups.

Each Session owns its attachment references and bytes. Sharing a reference
copies the snapshot into the destination Session, so deleting either owner
does not invalidate the other. Backends persist binary bytes with their own
Session transaction; only explicit portable backups encode bytes as base64.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.runtime.session.state import SessionStoreCoordinator


import base64
import hashlib
import json
from copy import deepcopy

from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES
from sagents.v2.runtime.session.journal import expand_command_event_references
from sagents.v2.runtime.artifact.contracts import ArtifactRef
from sagents.v2.runtime.artifact.video_storage import (
    VIDEO_COPY_RECEIPT_PREFIX,
    confirm_video_copy,
    delete_video_copies,
    video_copy_outcome,
    video_copy_outcome_id,
)


class SessionAttachmentMixin:
    supports_video_copy_cleanup = True

    async def run_with_hosted_video_copy(self, run_id, operation):
        store = cast("SessionStoreCoordinator", self)
        run = await store.get_run(run_id)
        async with store._session_operation(run.session_id):
            current = store._runs.get(run_id)
            if current is None or current.state in TERMINAL_RUN_STATES:
                raise store._attachment_error(
                    "media.run_inactive", "The video copy no longer has an active owning Run."
                )
            # A racing terminal transition or tree deletion must wait until
            # the local upload worker settles. Remote completion after a
            # timeout is reconciled using the separately committed receipt.
            return await operation()

    async def put_attachment(
        self, session_id, *, artifact_id, media_type, content, context, metadata=None
    ):
        store = cast("SessionStoreCoordinator", self)
        payload = b"".join([chunk async for chunk in content])
        reference = ArtifactRef(
            artifact_id=artifact_id,
            media_type=media_type,
            size_bytes=len(payload),
            digest="sha256:" + hashlib.sha256(payload).hexdigest(),
            metadata=deepcopy(metadata or {}),
        )
        await store.get_session(session_id)
        async with store._session_operation(session_id):
            store._authorize_session_actor_locked(session_id, context)
            return await store._put_attachment_locked(session_id, reference, payload)

    async def _put_attachment_locked(self, session_id, reference, payload):
        store = cast("SessionStoreCoordinator", self)
        session = store._sessions[session_id]
        existing = session.attachments.get(reference.artifact_id)
        if existing is not None:
            if (
                existing != reference
                or await store._read_attachment_bytes(session_id, reference.artifact_id)
                != payload
            ):
                raise store._attachment_error(
                    "artifact.id_conflict",
                    "Immutable session attachment already has different content.",
                )
            return existing.model_copy(deep=True)
        session.attachments[reference.artifact_id] = reference.model_copy(deep=True)
        store._attachment_payloads[(session_id, reference.artifact_id)] = payload
        session.revision += 1
        session.updated_at = store._clock()
        session.revision_sequences[session.revision] = session.last_sequence
        await store._settle_storage(store._commit_storage_locked(session_id))
        return reference.model_copy(deep=True)

    async def get_attachment(self, session_id, artifact_id, *, context):
        store = cast("SessionStoreCoordinator", self)
        await store.get_session(session_id)
        async with store._session_operation(session_id):
            store._authorize_session_actor_locked(session_id, context)
            reference = store._sessions[session_id].attachments.get(artifact_id)
            if reference is None:
                raise store._attachment_error(
                    "artifact.not_found", "Session attachment was not found."
                )
            payload = await store._read_attachment_bytes(session_id, artifact_id)
            store._validate_attachment(reference, payload)

        async def stream():
            yield payload

        return reference.model_copy(deep=True), stream()

    async def copy_attachment(
        self, source_session_id, target_session_id, artifact_id, *, context
    ):
        store = cast("SessionStoreCoordinator", self)
        await store.get_session(source_session_id)
        await store.get_session(target_session_id)
        async with store._session_operation(source_session_id, target_session_id):
            store._authorize_session_actor_locked(source_session_id, context)
            store._authorize_session_actor_locked(target_session_id, context)
            reference = store._sessions[source_session_id].attachments.get(artifact_id)
            if reference is None or artifact_id.startswith(VIDEO_COPY_RECEIPT_PREFIX):
                raise store._attachment_error(
                    "artifact.not_found", "Source session attachment was not found."
                )
            payload = await store._read_attachment_bytes(source_session_id, artifact_id)
            store._validate_attachment(reference, payload)
            return await store._put_attachment_locked(
                target_session_id, reference, payload
            )

    async def _inherit_attachments_locked(self, source_session_id, target_session_id):
        store = cast("SessionStoreCoordinator", self)
        source = store._sessions[source_session_id]
        target = store._sessions[target_session_id]
        async for artifact_id, payload in store._iter_attachment_bytes(
            source_session_id, ((key, ref.size_bytes) for key, ref in source.attachments.items()
                                if not key.startswith(VIDEO_COPY_RECEIPT_PREFIX)),
        ):
            reference = source.attachments[artifact_id]
            store._validate_attachment(reference, payload)
            target.attachments[artifact_id] = reference.model_copy(deep=True)
            store._attachment_payloads[(target_session_id, artifact_id)] = payload

    async def _iter_attachment_bytes(self, session_id, artifacts):
        for artifact_id, _ in artifacts:
            yield artifact_id, await self._read_attachment_bytes(session_id, artifact_id)

    async def _iter_backup_attachments(self, artifacts):
        for owner, artifact_id, _ in artifacts:
            yield owner, artifact_id, await self._read_attachment_bytes(owner, artifact_id)
    async def _delete_hosted_video_copies_locked(self, session_ids):
        store = cast("SessionStoreCoordinator", self)
        scopes = {}
        for session_id in sorted(session_ids):
            attachments = store._sessions[session_id].attachments
            for artifact_id, receipt in tuple(attachments.items()):
                if not artifact_id.startswith(VIDEO_COPY_RECEIPT_PREFIX) or "storage" not in receipt.metadata:
                    continue
                outcome = attachments.get(video_copy_outcome_id(artifact_id))
                if outcome is not None and outcome.metadata["outcome"] == "not_written":
                    continue
                if outcome is None:
                    await confirm_video_copy(receipt)
                    await store._put_attachment_locked(
                        session_id, video_copy_outcome(artifact_id, "committed"), b""
                    )
                    # The proof must survive a later partial S3 delete or a
                    # canonical deletion failure. Rebase rollback to the
                    # durable attachment revision before further side effects.
                    operation = store._operation.get()
                    if operation is not None and operation.undos is not None:
                        operation.undos[session_id] = store._capture_session_undo_locked(session_id)
                scope = (receipt.metadata["run_id"], json.dumps(receipt.metadata["storage"], sort_keys=True))
                scopes[scope] = receipt
        for receipt in scopes.values():
            await delete_video_copies(receipt)

    async def _read_attachment_bytes(self, session_id, artifact_id):
        store = cast("SessionStoreCoordinator", self)
        try:
            return store._attachment_payloads[(session_id, artifact_id)]
        except KeyError as exc:
            raise store._attachment_error(
                "artifact.not_found", "Session attachment bytes were not found."
            ) from exc

    def _pending_attachments(self, session_id):
        store = cast("SessionStoreCoordinator", self)
        return tuple(
            (artifact_id, payload)
            for (owner, artifact_id), payload in store._attachment_payloads.items()
            if owner == session_id
        )

    def _forget_attachment_bytes(self, session_id):
        store = cast("SessionStoreCoordinator", self)
        for key in tuple(store._attachment_payloads):
            if key[0] == session_id:
                store._attachment_payloads.pop(key)

    async def get_run_context(self, run_id):
        store = cast("SessionStoreCoordinator", self)
        await store.get_run(run_id)
        async with store._run_session_read(run_id):
            context = store._runs[run_id].request_context
            if context is None:
                raise store._attachment_error(
                    "session.owner_unknown", "Run has no durable request context."
                )
            return context.model_copy(deep=True)

    async def export_session_backup(self, session_id, *, context):
        store = cast("SessionStoreCoordinator", self)
        await store.get_session(session_id)
        descendants = await store.list_descendant_sessions(session_id)
        ids = (session_id, *(row.session_id for row in descendants))
        async with store._session_operation(*ids):
            entries = []
            by_owner = {}
            for owner in ids:
                store._authorize_session_actor_locked(owner, context)
                by_owner[owner] = []
                state = await self._dump_session_backup_state_locked(owner)
                for key in tuple(state["sessions"][0]["attachments"]):
                    if key.startswith(VIDEO_COPY_RECEIPT_PREFIX):
                        state["sessions"][0]["attachments"].pop(key)
                entries.append(
                    {
                        "format": "sage.session-backup/v1",
                        "state": state,
                        "attachments": by_owner[owner],
                    }
                )
            artifacts = (
                (owner, key, ref.size_bytes) for owner in ids
                for key, ref in store._sessions[owner].attachments.items()
                if not key.startswith(VIDEO_COPY_RECEIPT_PREFIX)
            )
            async for owner, artifact_id, payload in store._iter_backup_attachments(artifacts):
                reference = store._sessions[owner].attachments[artifact_id]
                store._validate_attachment(reference, payload)
                by_owner[owner].append({
                    "reference": reference.model_dump(mode="json"),
                    "content_base64": base64.b64encode(payload).decode("ascii"),
                })
            entries[0]["descendants"] = entries[1:]
            return entries[0]

    async def _dump_session_backup_state_locked(self, session_id):
        store = cast("SessionStoreCoordinator", self)
        return expand_command_event_references(store._dump_session_state_locked(session_id))

    def _validate_backup_entry(self, backup, context):
        # Validate the complete backup before changing any destination state.
        store = cast("SessionStoreCoordinator", self)
        if (
            not isinstance(backup, dict)
            or backup.get("format") != "sage.session-backup/v1"
        ):
            raise store._attachment_error(
                "session.backup_invalid", "Unsupported session backup format."
            )
        try:
            state = deepcopy(backup["state"])
            if not isinstance(state, dict):
                raise ValueError("state must be an object")
            probe = store._backup_probe()
            probe._load_state_locked(state)
        except (KeyError, ValueError, TypeError) as exc:
            raise store._attachment_error(
                "session.backup_invalid", "Invalid session backup state."
            ) from exc
        if len(probe._sessions) != 1:
            raise store._attachment_error(
                "session.backup_invalid", "Backup must contain exactly one session."
            )
        session_id = next(iter(probe._sessions))
        probe._authorize_session_actor_locked(session_id, context)
        payloads = {}
        try:
            for entry in backup.get("attachments", ()):
                reference = ArtifactRef.model_validate(entry["reference"])
                if reference.artifact_id.startswith(VIDEO_COPY_RECEIPT_PREFIX):
                    raise ValueError("backup cannot register hosted video copies")
                payload = base64.b64decode(entry["content_base64"], validate=True)
                store._validate_attachment(reference, payload)
                if (
                    reference
                    != probe._sessions[session_id].attachments.get(
                        reference.artifact_id
                    )
                    or reference.artifact_id in payloads
                ):
                    raise ValueError("attachment reference mismatch")
                payloads[reference.artifact_id] = payload
            if set(payloads) != set(probe._sessions[session_id].attachments):
                raise ValueError("backup is missing attachment bytes")
        except (ValueError, KeyError, TypeError) as exc:
            raise store._attachment_error(
                "session.backup_invalid",
                "Backup attachment content does not match its manifest.",
            ) from exc
        if any(row.session_id != session_id for row in probe._runs.values()):
            raise store._attachment_error(
                "session.backup_invalid", "Backup contains runs from another session."
            )
        return session_id, state, probe, payloads

    async def restore_session_backup(self, backup, *, context):
        store = cast("SessionStoreCoordinator", self)
        entries = [
            store._validate_backup_entry(entry, context)
            for entry in (backup, *backup.get("descendants", ()))
        ]
        for name in (
            "_runs",
            "_checkpoints",
            "_suspensions",
            "_interactions",
            "_session_commit_proposals",
        ):
            seen = set()
            for _, _, probe, _ in entries:
                incoming = set(getattr(probe, name))
                if seen & incoming:
                    raise store._attachment_error(
                        "session.backup_invalid",
                        "Backup sessions share conflicting identities.",
                    )
                seen.update(incoming)
        seen_starts = set()
        for _, _, probe, _ in entries:
            starts = probe._start_idempotency.keys()
            if starts & seen_starts:
                raise store._attachment_error("session.backup_invalid", "Backup sessions share start identities.")
            seen_starts.update(starts)
        root = entries[0][0]
        ids = [entry[0] for entry in entries]
        if len(set(ids)) != len(ids):
            raise store._attachment_error(
                "session.backup_invalid", "Duplicate session in backup."
            )
        # Ancestor-first storage paths; reject unrelated children and cycles.
        ordered = [entries[0]]
        remaining = entries[1:]
        while remaining:
            parents = {entry[0] for entry in ordered}
            ready = [
                entry
                for entry in remaining
                if entry[2]._sessions[entry[0]].parent_session_id in parents
            ]
            if not ready:
                raise store._attachment_error(
                    "session.backup_invalid", "Invalid backup session tree."
                )
            ordered.extend(ready)
            remaining = [
                entry
                for entry in remaining
                if entry[0] not in {row[0] for row in ready}
            ]
        await store._load_backup_destinations(ordered)
        # Validate all entries before writing any. Each session commits atomically;
        # exact already-restored sessions make interruption/retry resumable.
        await store._validate_backup_destinations(ordered)
        await store._restore_backup_entries(ordered)
        return await store.get_session(root)

    async def _load_backup_destinations(self, ordered):
        # Cold durable stores must load existing identities before conflict checks.
        store = cast("SessionStoreCoordinator", self)
        for sid, _, probe, _ in ordered:
            try:
                await store.get_session(sid)
            except SageV2Error as exc:
                if exc.info.code != "session.not_found":
                    raise
            for run_id in probe._runs:
                try:
                    run = await store.get_run(run_id)
                    await store.get_session(run.session_id)
                except SageV2Error as exc:
                    if exc.info.code not in {"run.not_found", "run_id.not_found"}:
                        raise

    async def _validate_backup_destinations(self, ordered):
        store = cast("SessionStoreCoordinator", self)
        for sid, state, probe, payloads in ordered:
            async with store._session_read(sid):
                await store._check_backup_destination(sid, state, probe, payloads)

    async def _restore_backup_entries(self, ordered):
        for entry in ordered:
            await self._restore_backup_entry(*entry)

    async def _check_backup_identity(self, session_id, state, probe):
        store = cast("SessionStoreCoordinator", self)
        if session_id in store._sessions:
            if await self._dump_session_backup_state_locked(session_id) != state:
                raise store._attachment_error(
                    "session.backup_conflict",
                    "Destination session differs from the backup.",
                )
            return True
        for incoming, existing in (
            (probe._runs, store._runs),
            (probe._checkpoints, store._checkpoints),
            (probe._suspensions, store._suspensions),
            (probe._interactions, store._interactions),
            (probe._session_commit_proposals, store._session_commit_proposals),
        ):
            if incoming.keys() & existing.keys():
                raise store._attachment_error(
                    "session.backup_conflict",
                    "Backup identities conflict with destination state.",
                )
        starts = probe._start_idempotency.keys()
        existing_starts = store._start_idempotency.keys()
        if starts & existing_starts:
            raise store._attachment_error("session.backup_conflict", "Backup start identities conflict with destination state.")
        return False

    def _check_backup_attachment(self, current, expected):
        if current != expected:
            raise self._attachment_error(
                "artifact.integrity_failed",
                "Restored attachment differs from backup.",
            )

    async def _check_backup_destination(self, session_id, state, probe, payloads):
        store = cast("SessionStoreCoordinator", self)
        if not await store._check_backup_identity(session_id, state, probe):
            return False
        async for artifact_id, current in store._iter_attachment_bytes(
            session_id, ((key, len(payload)) for key, payload in payloads.items()),
        ):
            store._check_backup_attachment(current, payloads[artifact_id])
        return True

    async def _restore_backup_entry(self, session_id, state, probe, payloads):
        store = cast("SessionStoreCoordinator", self)
        async with store._session_operation(session_id):
            if await store._check_backup_destination(session_id, state, probe, payloads):
                return
            store._restore_session_snapshots_locked({session_id: state})
            store._attachment_payloads.update(
                {(session_id, key): value for key, value in payloads.items()}
            )
            await store._settle_storage(store._commit_storage_locked(session_id))

    @staticmethod
    def _validate_attachment(reference, payload):
        if (
            reference.size_bytes != len(payload)
            or reference.digest != "sha256:" + hashlib.sha256(payload).hexdigest()
        ):
            raise SessionAttachmentMixin._attachment_error(
                "artifact.integrity_failed",
                "Session attachment checksum does not match.",
            )

    @staticmethod
    def _attachment_error(code, message):
        return SageV2Error(
            RuntimeErrorInfo(
                code=code,
                category=ErrorCategory.VALIDATION,
                message=message,
                safe_to_resume=True,
            )
        )
