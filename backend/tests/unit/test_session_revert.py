"""Revert and its undo on a real local snapshot store (v2 review 缺陷 21, 29)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from models.message import StepStartPart
from sandbox import sandbox_manager
from session.session import create_assistant_message, create_user_message, save_part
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



@pytest.mark.asyncio
async def test_bounded_revert_keeps_large_files_no_snapshot_holds(project, monkeypatch):
    from session.revert import revert_to_message, unrevert

    monkeypatch.setenv("OPENBOX_MANAGED_CACHE", "1")
    user_id, session_id = await _seed_session()
    sandbox = SimpleNamespace(execute=_execute)
    data = b"id,value\n" + b"1,2\n" * (BIG // 4)
    (project / "uploaded.csv").write_bytes(data)
    (project / "app.py").write_text("v1\n")
    before = await snapshot.track(session_id, sandbox)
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
