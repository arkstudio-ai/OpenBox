"""Process-local folds of long Sessions, read under the caller's transaction.

A model step reads the fold of the Session's current prefix. Replaying a long
Session (the personal assistant's single conversation) from its first event
for every step would be slow, so the fold of the previous prefix is kept and
extended with only the newer events. ``load_event_fold_locked`` is the one
reader; folds are pure (``session.event_fold``).
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
import asyncio
import os
from typing import Any

from sqlalchemy import event as sa_event, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.agent_event import AgentEvent
from db.models.session import Session
from session.event_fold import AgentEventProjectionError, EventFold


# Replay is pure CPU work. Keep a long transcript from stalling unrelated
# SSE streams on the ASGI loop, as trajectory file hashing already does.
PROJECTION_THREAD_MIN_EVENTS = 128
_PROJECTION_FIELDS = (
    "session_id", "sequence", "event_key", "kind", "run_id", "generation",
    "turn_id", "step_id", "message_id", "part_id", "tool_call_id", "payload",
)


# Process-local folds of recently used long Sessions. A fold is reused only
# after its last event is found unchanged at the same sequence (event ids are
# unique), and published only after the transaction that read it commits.
FOLD_CACHE_SIZE = max(0, int(os.environ.get("OPENBOX_EVENT_FOLD_CACHE", "16") or 0))
# Shorter Sessions replay faster than they would occupy the cache.
FOLD_CACHE_MIN_EVENTS = 64
FOLD_READ_BATCH = 2000
_FOLD_CACHE: OrderedDict[tuple[str, str], EventFold] = OrderedDict()
_FOLD_COLUMNS = ("id", *_PROJECTION_FIELDS)
_STAGED_FOLDS = "agent_event_folds"
# Tests install a checker that compares every loaded fold with a full replay.
_FOLD_VERIFIER = None


def clear_event_fold_cache() -> None:
    _FOLD_CACHE.clear()


def _publish_fold(fold: EventFold) -> None:
    if FOLD_CACHE_SIZE <= 0 or fold.sequence < FOLD_CACHE_MIN_EVENTS or not fold.model:
        return
    key = (str(fold.session_id), str(fold.user_id))
    current = _FOLD_CACHE.get(key)
    if current is not None and current is not fold and current.sequence > fold.sequence:
        return
    fold.shared = True
    _FOLD_CACHE[key] = fold
    _FOLD_CACHE.move_to_end(key)
    while len(_FOLD_CACHE) > FOLD_CACHE_SIZE:
        _FOLD_CACHE.popitem(last=False)


def _publish_staged_folds(session) -> None:
    # SQLAlchemy also reports releasing a SAVEPOINT as a commit; wait for the real one.
    if session.in_nested_transaction():
        return
    staged = session.info.get(_STAGED_FOLDS)
    if staged:
        folds = list(staged.values())
        staged.clear()
        for fold in folds:
            _publish_fold(fold)


def _discard_staged_folds(session) -> None:
    staged = session.info.get(_STAGED_FOLDS)
    if staged:
        staged.clear()


def _stage_fold(db: AsyncSession, fold: EventFold) -> None:
    """Publish this fold once the transaction that read its events commits."""
    session = db.sync_session
    staged = session.info.get(_STAGED_FOLDS)
    if staged is None:
        staged = session.info[_STAGED_FOLDS] = {}
        sa_event.listen(session, "after_commit", _publish_staged_folds)
        sa_event.listen(session, "after_rollback", _discard_staged_folds)
    staged[(str(fold.session_id), str(fold.user_id))] = fold


async def _event_rows(
    db: AsyncSession,
    session_row: Session,
    *,
    first_sequence: int,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    query = select(*(getattr(AgentEvent, name) for name in _FOLD_COLUMNS)).where(
        AgentEvent.session_id == session_row.id,
        AgentEvent.user_id == session_row.user_id,
        AgentEvent.sequence >= first_sequence,
    ).order_by(AgentEvent.sequence)
    if limit is not None:
        query = query.limit(limit)
    return [dict(row._mapping) for row in (await db.execute(query)).all()]


async def _fold_rows(fold: EventFold, rows: Sequence[Mapping[str, Any]]) -> None:
    """Apply plain event values; long runs go to a thread off the ASGI loop."""
    if len(rows) < PROJECTION_THREAD_MIN_EVENTS:
        for row in rows:
            fold.apply(row)
        return

    def apply_all() -> None:
        for row in rows:
            fold.apply(row)

    # Cancellation abandons the private fold; it was never published.
    await asyncio.to_thread(apply_all)


async def load_event_fold_locked(
    db: AsyncSession,
    session_row: Session,
    base: EventFold | None = None,
) -> EventFold:
    """The fold of this Session's current prefix, read under the caller's lock.

    ``base`` (or the cached fold of an earlier prefix) is extended with only
    the newer events after checking its last event is unchanged; otherwise
    the whole prefix is replayed. The result may be shared: never ``apply``
    to it directly.
    """
    key = (session_row.id, session_row.user_id)
    start = base if base is not None else _FOLD_CACHE.get(key)
    if start is not None and (start.session_id, start.user_id) == key and start.model:
        rows = await _event_rows(db, session_row, first_sequence=start.sequence)
        if rows and rows[0]["sequence"] == start.sequence and rows[0]["id"] == start.last_event_id:
            fold = start
            if len(rows) > 1:
                fold = start.clone() if start.shared else start
                await _fold_rows(fold, rows[1:])
            _stage_fold(db, fold)
            if _FOLD_VERIFIER is not None:
                await _FOLD_VERIFIER(db, session_row, fold)
            return fold
        if base is None and _FOLD_CACHE.get(key) is start:
            _FOLD_CACHE.pop(key, None)
    fold = EventFold(user_id=session_row.user_id)
    first = 1
    while True:
        rows = await _event_rows(db, session_row, first_sequence=first, limit=FOLD_READ_BATCH)
        if rows:
            await _fold_rows(fold, rows)
            first = int(rows[-1]["sequence"]) + 1
        if len(rows) < FOLD_READ_BATCH:
            break
    if not fold.sequence:
        raise AgentEventProjectionError("Session has no canonical Agent events")
    _stage_fold(db, fold)
    if _FOLD_VERIFIER is not None:
        await _FOLD_VERIFIER(db, session_row, fold)
    return fold


async def _project_fold(projector, fold: EventFold, *args):
    """Project a fold under the caller's lock, off the ASGI loop when it is long."""
    if fold.sequence < PROJECTION_THREAD_MIN_EVENTS:
        return projector(fold, *args)
    # The fold is private to this call or published (immutable); the thread
    # only reads it. Cancellation discards the pure computation.
    return await asyncio.to_thread(projector, fold, *args)
