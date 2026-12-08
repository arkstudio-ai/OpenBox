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
    snapshot._ready.clear()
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
