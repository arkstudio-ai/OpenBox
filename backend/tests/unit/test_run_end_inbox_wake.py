"""Every run end wakes the input queued behind the run, not only a run that finishes normally.

A follow-up accepted while a run holds the Session waits for that run. Only
``_finalize_run`` woke the Inbox, so a run that ended any other way (revoked,
its turn's input refused) left the follow-up for the next recovery pass, up to
15 s later. ``_close_run`` now wakes it once the release has committed.
"""
import asyncio
import contextvars

import pytest

from agent import inbox
from agent.extensions import Outcome, Refusal
from db.models.session import Session
from question import runtime
from session.session import create_user_message
from tests.unit.test_durable_questions import read, state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import _harness


class _InputRefused(Exception):
    """A plugin's refusal of the turn's input (``Outcome.FAIL_TURN``)."""


@pytest.mark.parametrize("ending", ["revoked", "turn_failed"])
async def test_a_follow_up_runs_as_soon_as_the_run_it_waited_for_ends(state, monkeypatch, ending):
    harness = _harness(monkeypatch, "baseline")
    monkeypatch.setattr(harness.loop, "refused", lambda error: Refusal(
        code="INPUT_REFUSED", message="refused", outcome=Outcome.FAIL_TURN)
        if isinstance(error, _InputRefused) else None)
    requests, systems = [], []

    async def provider(*args, **kwargs):
        requests.append(kwargs.get("messages"))
        yield {"type": "text_delta", "text": "Done."}
        yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(harness.processor, "stream_llm", provider)

    async def system(*args, **kwargs):
        systems.append(1)
        if len(systems) == 1:
            # The follow-up arrives from another request while this run holds the Session,
            # then the run ends before its provider call.
            await asyncio.get_running_loop().create_task(inbox.accept_inbox_item(
                session_id="s1", user_id="u1", delivery="followup", prompt="And then?"),
                context=contextvars.Context())
            if ending == "revoked":
                raise runtime.RunRevoked(runtime.current_run.get(), "superseded", "step")
            raise _InputRefused()
        return ["Test conversation"]
    monkeypatch.setattr(harness.loop, "_build_system_prompt", system)
    endings = []
    handler = "_on_run_revoked" if ending == "revoked" else "_on_turn_failed"
    original = getattr(harness.loop, handler)

    async def observed(*args):
        endings.append(handler)
        return await original(*args)
    monkeypatch.setattr(harness.loop, handler, observed)
    # No recovery pass runs in this test: only a wake started by the run's end can run the follow-up.
    await create_user_message("s1", "Work", user_id="u1")
    await harness.loop.run_loop("s1", "u1")

    for _ in range(50):
        if requests and not inbox._wake_tasks:
            break
        await asyncio.sleep(0.05)
    assert endings == [handler] and len(requests) == 1
    assert "And then?" in str(requests[0][-1])
    assert (await read(Session, "s1")).status == "idle"
