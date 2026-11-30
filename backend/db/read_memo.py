"""Read a stable row once for a stretch of read-only work.

Preparing one model request reads some rows several times: the session's todo
list (tool exposure, the size estimate, the frozen request) and the user's
preferences (device locale, UI mode). Inside an open ``ReadMemo`` the readers
that take part (``session.todo.get_todo``, ``PreferenceRepo.get``) read each key
once and hand out copies; their writers forget the key in the same task.

Only the opener decides how long that is, and it must not span work that writes
these rows and reads them back (tool bodies, read-modify-write). A write from
another task or process during the stretch is seen from the next memo on, as a
read taken at the stretch's first read would have missed it too. Tasks started
inside the stretch inherit the memo; once it is closed they read afresh.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Hashable, Iterator, TypeVar


class ReadMemo:
    """One stretch's reads; closed for good once the stretch ends."""

    __slots__ = ("values", "open")

    def __init__(self) -> None:
        self.values: dict[Hashable, Any] = {}
        self.open = True

    def close(self) -> None:
        self.open = False
        self.values.clear()


_current: ContextVar[ReadMemo | None] = ContextVar("db_read_memo", default=None)


@contextmanager
def reading(memo: ReadMemo | None) -> Iterator[None]:
    """Make ``memo`` the current memo for the block; None runs it without one."""
    token = _current.set(memo)
    try:
        yield
    finally:
        _current.reset(token)


_T = TypeVar("_T")
_MISSING = object()


def read_resource(key: Hashable, create: Callable[[], _T]) -> _T:
    """Share a reader's private resource during preparation; outside it, construct a fresh one."""
    memo = _current.get()
    if memo is None or not memo.open:
        return create()
    cached = memo.values.get(key, _MISSING)
    if cached is not _MISSING:
        return cached
    value = create()
    if memo.open:
        memo.values[key] = value
    return value


async def memoized(key: Hashable, load: Callable[[], Awaitable[Any]]) -> Any:
    """``await load()``, once per key while the current memo is open; always a fresh copy."""
    memo = _current.get()
    if memo is None or not memo.open:
        return await load()
    if key not in memo.values:
        value = await load()
        if not memo.open:
            return value
        memo.values[key] = value
    return copy.deepcopy(memo.values[key])


def forget(key: Hashable) -> None:
    """A write of ``key`` in this task: the next read inside the memo reads it again."""
    memo = _current.get()
    if memo is not None:
        memo.values.pop(key, None)
