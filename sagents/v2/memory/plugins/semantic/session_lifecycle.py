"""Authoritative memory deletion guards, separate from derived cache cleanup."""
import inspect
from typing import cast

from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.errors import ErrorCategory, NotFoundError, SageV2Error
from sagents.v2.contracts.run_state import SessionSnapshot
from sagents.v2.runtime.session.access import AuthorizedSessionAccess, LOGGER
from sagents.v2.runtime.session.contracts import ConditionalSessionDeletion


def session_store_namespace(runtime):
    import hashlib
    import json
    selection = runtime.selections("session.store")
    identity = {"selection": selection[0].model_dump(mode="json") if selection else None,
                "state_root": runtime.state_root}
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


class SemanticSessionDeletionGuard:
    def __init__(self, store, *, namespace="direct"):
        from sagents.v2.memory.plugins.semantic.engine import validate_managed_provider
        validate_managed_provider(store)
        self.store = store
        self.namespace = namespace
        self._recovery_cursor = None

    async def prepare(self, session):
        return await self.store.cancel_session(session.session_id, session_token=session.created_at.isoformat(timespec="microseconds"),
            recovery_namespace=self.namespace, session=session)

    async def rollback(self, session, deletion_token):
        await self.store.resume_session(session.session_id, session_token=session.created_at.isoformat(timespec="microseconds"),deletion_token=deletion_token)

    async def commit(self, session):
        await self.store.purge_session(session.session_id, session_token=session.created_at.isoformat(timespec="microseconds"))

    async def mark_rollback(self, prepared):
        await self.store.mark_deletion_rollback(self.namespace, [token for _, token in prepared])

    async def recover(self, sessions):
        rows = await self.store.pending_deletions(self.namespace, after=self._recovery_cursor)
        errors = []
        for token, payload, state in rows:
            try:
                old = SessionSnapshot.model_validate_json(payload)
                try:
                    current = await sessions.get_session(old.session_id)
                except NotFoundError as exc:
                    if exc.info.code != "session.not_found":
                        raise
                    current = None
                if current is None or current.created_at != old.created_at:
                    await self.commit(old)
                elif state == "rollback":
                    await self.rollback(old, token)
                # A live pending deletion may still be executing. Never guess rollback.
            except Exception as exc:
                errors.append(exc)
        self._recovery_cursor = rows[-1][0] if len(rows) == 100 else None
        if errors:
            for error in errors[1:]:
                errors[0].add_note(str(error))
            raise errors[0]


class SemanticSessionAccess(AuthorizedSessionAccess):
    """Fence learning around canonical deletion only for the selected engine."""

    def __init__(self, session_store, *, deletion_guard, **kwargs):
        parameters = inspect.signature(session_store.delete_session).parameters
        if not {"context", "expected_sessions"}.issubset(parameters) and not any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
            raise ValueError("structured memory requires atomic conditional Session deletion")
        super().__init__(session_store, **kwargs)
        self._conditional_deletion = cast(ConditionalSessionDeletion, session_store)
        self._deletion_guard = deletion_guard

    async def recover_deletions(self):
        await self._deletion_guard.recover(self._session_store)

    async def delete_session(self, session_id: str, context: RequestContext, *,
                             require_derived_cleanup: bool = False) -> None:
        # A cancelled request must not detach a database worker between
        # establishing the fence and committing/rolling back deletion.
        import asyncio
        from anyio import CancelScope
        task = asyncio.create_task(self._delete_session(session_id,context,require_derived_cleanup=require_derived_cleanup))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            with CancelScope(shield=True):
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
            task.result()
            raise

    async def _delete_session(self, session_id, context, *, require_derived_cleanup):
        await self.recover_deletions()
        root_session = await self._session_store.get_session(session_id)
        await self._authorize(session_id, context)
        descendant_ids = getattr(self._session_store, "list_workspace_descendant_ids", None)
        if callable(descendant_ids):
            deleted_session_ids = (session_id, *await descendant_ids((session_id,)))
        else:
            descendants = await self._session_store.list_descendant_sessions(session_id)
            deleted_session_ids = (session_id, *(value.session_id for value in descendants))
        prepared = []
        canonical_started = False
        try:
            for deleted_session_id in deleted_session_ids:
                session = root_session if deleted_session_id == session_id else await self._session_store.get_session(deleted_session_id)
                deletion_token = await self._deletion_guard.prepare(session)
                prepared.append((session,deletion_token))
            if require_derived_cleanup:
                # Keep the canonical tree discoverable until every external
                # cleaner succeeds so an interrupted purge can retry all children.
                for deleted_session_id in deleted_session_ids:
                    for cleaner in self._derived_state_cleaners:
                        await cleaner.forget_session(deleted_session_id)
            canonical_started = True
            await self._conditional_deletion.delete_session(session_id, context=context,
                expected_sessions=tuple(session for session,_ in prepared))
        except BaseException as original:
            reversible = []
            for session, token in prepared:
                try:
                    try:
                        current = await self._session_store.get_session(session.session_id)
                    except NotFoundError as exc:
                        if exc.info.code != "session.not_found":
                            raise
                        current = None
                    if current is None or current.created_at != session.created_at:
                        await self._deletion_guard.commit(session)
                    elif not canonical_started or (isinstance(original, SageV2Error) and original.info.category in {
                            ErrorCategory.CONFLICT, ErrorCategory.AUTHORIZATION, ErrorCategory.VALIDATION}):
                        reversible.append((session,token))
                    # Unknown commit outcome retains the journal and fence for recovery.
                except Exception as exc:
                    original.add_note(f"deletion outcome reconciliation failed: {exc}")
            try:
                await self._deletion_guard.mark_rollback(reversible)
            except Exception as exc:
                original.add_note(f"could not persist deletion rollback: {exc}")
            for session,deletion_token in reversed(reversible):
                try:
                    await self._deletion_guard.rollback(session,deletion_token)
                except Exception as exc:
                    original.add_note(f"deletion rollback failed for {session.session_id}: {exc}")
            raise
        for session,_ in prepared:
            await self._deletion_guard.commit(session)
        if require_derived_cleanup:
            return
        for deleted_session_id in deleted_session_ids:
            for cleaner in self._derived_state_cleaners:
                try:
                    await cleaner.forget_session(deleted_session_id)
                except Exception as exc:
                    # Canonical deletion is already committed. Derived cleanup must
                    # never turn that acknowledged fact into a client-visible failure.
                    LOGGER.exception(
                        "session.derived_cleanup.failed",
                        "failed to clean derived state for deleted Session",
                        exc,
                        cleaner=type(cleaner).__name__,
                        session_id=deleted_session_id,
                    )
