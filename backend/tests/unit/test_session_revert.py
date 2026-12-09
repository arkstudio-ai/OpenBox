"""Revert and its undo on a real local snapshot store (v2 review 缺陷 21, 29)."""
from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agent.driver import reserve_run
from api import sessions as routes
from models.message import StepStartPart
from sandbox import sandbox_manager
from session.session import create_assistant_message, create_user_message, get_session, save_part
from snapshot import snapshot
from tests.unit.test_event_range_compaction_fork import _seed_session

BIG = 3 * 1024 * 1024


async def _execute(command, *, workdir, **kwargs):
    process = await asyncio.create_subprocess_shell(
        command, cwd=workdir, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await process.communicate()
    return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode(), stderr=stderr.decode())


@pytest.fixture
def project(tmp_path, monkeypatch):
    """One project directory and its snapshot store, driven like the desktop's."""
    workdir = tmp_path / "project"
    workdir.mkdir()
    store = snapshot.Store(str(tmp_path / "snapshots" / "project"), str(workdir))
    monkeypatch.setattr(snapshot, "_store", AsyncMock(return_value=store))
    monkeypatch.setattr(sandbox_manager, "get_client",
                        AsyncMock(return_value=SimpleNamespace(execute=_execute)))
    return workdir


async def _turn_with_snapshot(session_id: str, user_id: str, tree: str) -> str:
    user = await create_user_message(session_id, "change the code", user_id=user_id)
    reply = await create_assistant_message(session_id, user.id, model_id="openai/test", user_id=user_id)
    await save_part(StepStartPart(session_id=session_id, message_id=reply.id, snapshot=tree),
                    is_new=True, user_id=user_id)
    return reply.id


def _restart_worker():
    """Forget everything a backend process keeps in memory about reverts."""
    import session.revert
    snapshot._locks.clear()
    return importlib.reload(session.revert)


@pytest.mark.asyncio
async def test_bounded_revert_keeps_large_files_no_snapshot_holds(project, monkeypatch):
    from session.revert import revert_to_message, unrevert

    # A desktop under the managed cache keeps bounded code-only snapshots.
    sandbox = SimpleNamespace(execute=_execute, bounded_snapshots=True)
    monkeypatch.setattr(sandbox_manager, "get_client", AsyncMock(return_value=sandbox))
    user_id, session_id = await _seed_session()
    data = b"id,value\n" + b"1,2\n" * (BIG // 4)
    (project / "uploaded.csv").write_bytes(data)
    (project / "app.py").write_text("v1\n")
    before = await snapshot.track(session_id, sandbox)
    assert (project.parent / "snapshots" / "project" / "openbox-managed-v1").is_file()
    message_id = await _turn_with_snapshot(session_id, user_id, before)

    (project / "app.py").write_text("v2\n")
    (project / "helper.py").write_text("added by the agent\n")
    (project / "report.pdf").write_bytes(b"%PDF" + b"0" * BIG)

    assert await revert_to_message(session_id, message_id, user_id=user_id) is True
    assert (project / "app.py").read_text() == "v1\n"
    assert not (project / "helper.py").exists()
    # Neither large file is in any bounded snapshot, so nothing could bring it back.
    assert (project / "uploaded.csv").read_bytes() == data
    assert (project / "report.pdf").stat().st_size == BIG + 4

    assert await unrevert(session_id, user_id=user_id) is True
    assert (project / "app.py").read_text() == "v2\n"
    assert (project / "helper.py").read_text() == "added by the agent\n"
    assert (project / "uploaded.csv").read_bytes() == data


async def _agent_changed_files(project, session_id: str, user_id: str) -> str:
    """Return the reply id whose step started before the agent changed two files."""
    (project / "app.py").write_text("v1\n")
    before = await snapshot.track(session_id, SimpleNamespace(execute=_execute))
    message_id = await _turn_with_snapshot(session_id, user_id, before)
    (project / "app.py").write_text("v2\n")
    (project / "helper.py").write_text("added by the agent\n")
    return message_id


@pytest.mark.asyncio
async def test_unrevert_works_after_the_backend_restarts(project):
    from session.revert import revert_to_message

    user_id, session_id = await _seed_session()
    message_id = await _agent_changed_files(project, session_id, user_id)
    assert await revert_to_message(session_id, message_id, user_id=user_id) is True
    assert not (project / "helper.py").exists()

    revert = _restart_worker()
    assert await revert.unrevert(session_id, user_id=user_id) is True
    assert (project / "app.py").read_text() == "v2\n"
    assert (project / "helper.py").read_text() == "added by the agent\n"
    # The undo is spent: a second one has nothing to restore.
    assert await revert.unrevert(session_id, user_id=user_id) is False


@pytest.mark.asyncio
async def test_revert_and_its_undo_refuse_while_a_run_is_live(project, monkeypatch):
    from session.revert import revert_to_message

    user_id, session_id = await _seed_session()
    message_id = await _agent_changed_files(project, session_id, user_id)
    session = await get_session(session_id, user_id=user_id)
    monkeypatch.setattr(routes, "_require_session_owned", AsyncMock(return_value=session))
    current_user = {"user_id": user_id}

    lease = await reserve_run(session_id, user_id)
    try:
        with pytest.raises(HTTPException) as refused:
            await routes.revert_to_message(session_id, message_id, current_user)
        assert refused.value.status_code == 409
        assert (project / "helper.py").exists()
    finally:
        await lease.release(session_status="idle")

    assert await revert_to_message(session_id, message_id, user_id=user_id) is True
    lease = await reserve_run(session_id, user_id)
    try:
        with pytest.raises(HTTPException) as refused:
            await routes.unrevert(session_id, current_user)
        assert refused.value.status_code == 409
        assert not (project / "helper.py").exists()
    finally:
        await lease.release(session_status="idle")
    assert await routes.unrevert(session_id, current_user) == {"ok": True}
    assert (project / "helper.py").exists()


@pytest.mark.asyncio
async def test_an_undo_after_a_later_turn_is_refused_and_keeps_that_turns_files(project, monkeypatch):
    """Undoing a revert once the conversation went on would remove what the later turns made."""
    from session.revert import revert_to_message

    user_id, session_id = await _seed_session()
    message_id = await _agent_changed_files(project, session_id, user_id)
    assert await revert_to_message(session_id, message_id, user_id=user_id) is True
    # The conversation goes on from the reverted files.
    sandbox = await sandbox_manager.get_client()
    await _turn_with_snapshot(session_id, user_id, await snapshot.track(session_id, sandbox))
    (project / "later.py").write_text("made after the revert\n")
    session = await get_session(session_id, user_id=user_id)
    monkeypatch.setattr(routes, "_require_session_owned", AsyncMock(return_value=session))

    with pytest.raises(HTTPException) as refused:
        await routes.unrevert(session_id, {"user_id": user_id})

    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "REVERT_SUPERSEDED"
    assert (project / "later.py").read_text() == "made after the revert\n"
    assert not (project / "helper.py").exists()


@pytest.mark.asyncio
async def test_a_revert_point_saved_as_a_bare_tree_is_read_but_not_undone(project):
    """A point saved before the newest message was kept with it cannot show the conversation stood still."""
    from session.revert import RevertSupersededError, revert_to_message, unrevert

    user_id, session_id = await _seed_session()
    message_id = await _agent_changed_files(project, session_id, user_id)
    assert await revert_to_message(session_id, message_id, user_id=user_id) is True
    sandbox = await sandbox_manager.get_client()
    point = await snapshot.revert_point(session_id, sandbox)
    store = await snapshot._store(session_id)
    ref = snapshot._revert_ref(session_id)
    assert (await _execute(store.git("update-ref", ref, point.tree), workdir=store.workdir)).exit_code == 0

    assert await snapshot.revert_point(session_id, sandbox) == snapshot.RevertPoint(
        target=point.tree, tree=point.tree, last_message_id=None)
    with pytest.raises(RevertSupersededError):
        await unrevert(session_id, user_id=user_id)
    assert not (project / "helper.py").exists()


@pytest.mark.asyncio
async def test_a_revert_waits_for_a_subagent_of_its_session(project):
    """A subagent works in its root session's directory: a revert must not move files under its run."""
    from datetime import datetime, timezone
    from db.base import get_db_session
    from db.models.session import Session
    from db.models.subagent import SubagentDescriptor
    from session.revert import RevertBusyError, revert_to_message, unrevert

    user_id, session_id = await _seed_session()
    message_id = await _agent_changed_files(project, session_id, user_id)
    root = await get_session(session_id, user_id=user_id)
    child = f"{session_id}_child"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=child, user_id=user_id, project_id=root.project_id, title="child",
                       agent="general", model="openai/test", status="idle", token_usage={},
                       tool_exposure_state={}, created_at=now, updated_at=now))
        await db.flush()
        db.add(SubagentDescriptor(id=f"{session_id}_desc", user_id=user_id, project_id=root.project_id,
                                  parent_session_id=session_id, child_session_id=child,
                                  root_session_id=session_id, depth=1, subagent_type="general",
                                  lifecycle="one_shot", authority_snapshot={}, state="active", generation=1,
                                  created_at=now, updated_at=now))

    lease = await reserve_run(child, user_id)
    try:
        with pytest.raises(RevertBusyError):
            await revert_to_message(session_id, message_id, user_id=user_id)
        assert (project / "helper.py").exists()
    finally:
        await lease.release(session_status="idle")

    assert await revert_to_message(session_id, message_id, user_id=user_id) is True
    lease = await reserve_run(child, user_id)
    try:
        with pytest.raises(RevertBusyError):
            await unrevert(session_id, user_id=user_id)
    finally:
        await lease.release(session_status="idle")
    assert await unrevert(session_id, user_id=user_id) is True
    assert (project / "helper.py").exists()


async def _sibling(session_id: str, user_id: str) -> str:
    """Another conversation in the same project: it works in the same directory."""
    from datetime import datetime, timezone
    from db.base import get_db_session
    from db.models.session import Session
    root = await get_session(session_id, user_id=user_id)
    sibling = f"{session_id}_sibling"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=sibling, user_id=user_id, project_id=root.project_id, title="sibling",
                       agent="general", model="openai/test", status="idle", token_usage={},
                       tool_exposure_state={}, created_at=now, updated_at=now))
    return sibling


@pytest.mark.asyncio
async def test_a_revert_waits_for_a_run_of_another_session_in_the_project(project):
    """The project's sessions share one directory; a restore must not move files under any of their runs."""
    from session.revert import RevertBusyError, revert_to_message, unrevert

    user_id, session_id = await _seed_session()
    message_id = await _agent_changed_files(project, session_id, user_id)
    sibling = await _sibling(session_id, user_id)

    lease = await reserve_run(sibling, user_id)
    try:
        with pytest.raises(RevertBusyError):
            await revert_to_message(session_id, message_id, user_id=user_id)
        assert (project / "helper.py").exists()
    finally:
        await lease.release(session_status="idle")

    assert await revert_to_message(session_id, message_id, user_id=user_id) is True
    lease = await reserve_run(sibling, user_id)
    try:
        with pytest.raises(RevertBusyError):
            await unrevert(session_id, user_id=user_id)
        assert not (project / "helper.py").exists()
    finally:
        await lease.release(session_status="idle")
    assert await unrevert(session_id, user_id=user_id) is True


@pytest.mark.asyncio
async def test_the_busy_check_holds_the_session_rows_through_the_restore(project, monkeypatch):
    """Check-then-act: a run start locks its Session row first, so the revert keeps those rows locked until restored."""
    from contextlib import asynccontextmanager
    from sqlalchemy.dialects import postgresql
    import db.base
    from session.revert import revert_to_message, unrevert

    user_id, session_id = await _seed_session()
    message_id = await _agent_changed_files(project, session_id, user_id)
    await _sibling(session_id, user_id)  # a second row under the lock
    events = []
    opened = db.base.get_db_session

    @asynccontextmanager
    async def watched(*args, **kwargs):
        async with opened(*args, **kwargs) as db_session:
            execute = db_session.execute

            async def recorded(statement, *a, **k):
                sql = str(statement.compile(dialect=postgresql.dialect()))
                if "FOR UPDATE" in sql:
                    events.append(("lock", sql))
                return await execute(statement, *a, **k)

            db_session.execute = recorded
            events.append(("open", kwargs.get("read_only", False)))
            yield db_session
        events.append(("close", kwargs.get("read_only", False)))

    restore = snapshot.restore

    async def restoring(*args, **kwargs):
        events.append(("restore", None))
        return await restore(*args, **kwargs)

    monkeypatch.setattr(db.base, "get_db_session", watched)
    monkeypatch.setattr(snapshot, "restore", restoring)

    for undo in (False, True):
        events.clear()
        if undo:
            assert await unrevert(session_id, user_id=user_id) is True
        else:
            assert await revert_to_message(session_id, message_id, user_id=user_id) is True
        locks = [sql for kind, sql in events if kind == "lock"]
        assert len(locks) == 1 and "FROM sessions" in locks[0] and locks[0].endswith("FOR UPDATE NOWAIT")
        held = events.index(("lock", locks[0]))
        assert ("open", True) in events[:held]
        assert events.index(("restore", None)) > held
        assert events.index(("close", True), held) > events.index(("restore", None))


@pytest.mark.asyncio
async def test_a_session_row_another_transaction_holds_reads_as_busy(project, monkeypatch):
    """The lock does not wait: a run starting or writing holds its row, and waiting could deadlock with it."""
    from contextlib import asynccontextmanager
    from sqlalchemy.exc import OperationalError
    import db.base
    from session.revert import RevertBusyError, revert_to_message

    user_id, session_id = await _seed_session()
    message_id = await _agent_changed_files(project, session_id, user_id)
    opened = db.base.get_db_session

    class LockNotAvailable(Exception):
        sqlstate = "55P03"

    @asynccontextmanager
    async def contended(*args, **kwargs):
        async with opened(*args, **kwargs) as db_session:
            execute = db_session.execute

            async def refuse_locks(statement, *a, **k):
                if getattr(statement, "_for_update_arg", None) is not None:
                    raise OperationalError("SELECT ... FOR UPDATE NOWAIT", {}, LockNotAvailable())
                return await execute(statement, *a, **k)

            db_session.execute = refuse_locks
            yield db_session

    monkeypatch.setattr(db.base, "get_db_session", contended)
    with pytest.raises(RevertBusyError):
        await revert_to_message(session_id, message_id, user_id=user_id)
    assert (project / "helper.py").exists()
