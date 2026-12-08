"""A command whose request is gone must not keep running in the sandbox."""
import asyncio
import json
import os
import signal
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from tests.unit.test_action_server_desktop_lease import request, server


@pytest.fixture(autouse=True)
def unfenced(monkeypatch):
    monkeypatch.setattr(server, "EventSourceResponse", lambda generator: generator)
    monkeypatch.setattr(server, "_validate_desktop_lease", AsyncMock())
    monkeypatch.setattr(server, "resource_checkpoint", AsyncMock())
    monkeypatch.setattr(server, "prepare_child", lambda argv, env: (argv, env))
    monkeypatch.setattr(server, "_emit_execute_trace", lambda *a, **k: None)


def _alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except PermissionError:  # macOS: only unreaped zombies are left in the group
        return True
    except ProcessLookupError:
        return False


async def _group_of(pidfile) -> int:
    async with asyncio.timeout(5):
        while not (pidfile.exists() and pidfile.read_text().strip()):
            await asyncio.sleep(.02)
    return int(pidfile.read_text())


async def _gone(pgid: int) -> bool:
    for _ in range(100):
        if not _alive(pgid):
            return True
        await asyncio.sleep(.02)
    os.killpg(pgid, signal.SIGKILL)
    return False


def _hanging(tmp_path):
    # A foreground and a background child, as an ffmpeg pipeline would have.
    pidfile = tmp_path / "pid"
    command = f"echo $$ > {pidfile}; sleep 30 & sleep 30; wait"
    return server.ExecuteRequest(command=command, workdir=str(tmp_path), timeout=60, idle_timeout=30), pidfile


async def test_a_cancelled_execute_request_kills_its_process_group(tmp_path):
    req, pidfile = _hanging(tmp_path)
    task = asyncio.create_task(server.execute(req, request()))
    pgid = await _group_of(pidfile)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _gone(pgid)


async def test_a_disconnected_execute_client_gets_its_process_group_killed(tmp_path):
    req, pidfile = _hanging(tmp_path)
    left = asyncio.Event()

    async def receive():
        await left.wait()
        return {"type": "http.disconnect"}

    task = asyncio.create_task(server.execute(req, Request(
        {"type": "http", "method": "POST", "path": "/execute", "headers": []}, receive)))
    pgid = await _group_of(pidfile)
    left.set()
    response = await asyncio.wait_for(task, 5)
    assert response.exit_code == -1 and "disconnected" in response.stderr
    assert await _gone(pgid)


async def test_closing_an_execute_stream_kills_the_running_command(tmp_path):
    req, pidfile = _hanging(tmp_path)
    stream = await server.execute_stream(req, request())
    started = await anext(stream)
    assert started["event"] == "started"
    pgid = await _group_of(pidfile)
    await stream.aclose()
    assert await _gone(pgid)


async def test_a_background_job_outlives_a_stream_that_finished_normally(tmp_path):
    pidfile = tmp_path / "pid"
    stream = await server.execute_stream(server.ExecuteRequest(
        command=f"sleep 30 > /dev/null 2>&1 & echo $! > {pidfile}", workdir=str(tmp_path),
        timeout=10, idle_timeout=5), request())
    events = [event async for event in stream]
    assert json.loads(events[-1]["data"])["exit_code"] == 0
    job = int(pidfile.read_text())
    try:
        os.kill(job, 0)
    finally:
        os.killpg(os.getpgid(job), signal.SIGKILL)
