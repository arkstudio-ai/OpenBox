"""Bookkeeping of recalls started at an input's claim (memory.recall_ahead)."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from memory import recall_ahead
from memory.recall_ahead import RecallInputs


def _inputs(**changes):
    values = dict(query="q", recent=(("user", "hi"),), user_id="u", workspace_id="w", project_id=None,
                  include_all_projects=True, run_id="r", model_id="m")
    values.update(changes)
    return RecallInputs(**values)


def _entry(key, inputs, coroutine, *, age=0.0):
    entry = recall_ahead._Early(started=recall_ahead.time.monotonic() - age, inputs=inputs)
    entry.task = asyncio.get_running_loop().create_task(coroutine)
    recall_ahead._early[key] = entry
    return entry


async def _value(value):
    return value


async def _never():
    await asyncio.Event().wait()


async def _fails():
    raise RuntimeError("router down")


async def test_only_the_same_question_is_adopted(monkeypatch):
    monkeypatch.setattr(recall_ahead, "_early", {})
    same = _entry(("s", "m1"), _inputs(), _value({"items": []}))
    assert recall_ahead.adopt("s", "m1", _inputs()) is same.task
    assert await same.task == {"items": []}
    other = _entry(("s", "m2"), _inputs(), _never())
    assert recall_ahead.adopt("s", "m2", _inputs(model_id="n")) is None
    await asyncio.sleep(0)
    assert other.task.cancelled()
    assert recall_ahead.adopt("s", "missing", _inputs()) is None
    assert recall_ahead._early == {}


async def test_inputs_not_known_yet_or_a_failed_recall_are_not_adopted(monkeypatch):
    monkeypatch.setattr(recall_ahead, "_early", {})
    pending = _entry(("s", "m1"), None, _never())
    assert recall_ahead.adopt("s", "m1", _inputs()) is None
    failed = _entry(("s", "m2"), _inputs(), _fails())
    await asyncio.sleep(0)
    assert failed.task.done()
    assert recall_ahead.adopt("s", "m2", _inputs()) is None
    await asyncio.sleep(0)
    assert pending.task.cancelled()


async def test_a_finished_run_and_age_or_count_drop_unadopted_recalls(monkeypatch):
    monkeypatch.setattr(recall_ahead, "_early", {})
    mine = _entry(("s", "m1"), _inputs(), _never())
    theirs = _entry(("t", "m1"), _inputs(), _never())
    recall_ahead.discard("s")
    await asyncio.sleep(0)
    assert mine.task.cancelled() and not theirs.task.cancelled()
    old = _entry(("t", "old"), _inputs(), _never(), age=recall_ahead.MAX_AGE_SECONDS + 1)
    monkeypatch.setattr(recall_ahead, "MAX_ENTRIES", 2)
    recall_ahead._prune()
    await asyncio.sleep(0)
    assert old.task.cancelled() and ("t", "old") not in recall_ahead._early
    assert set(recall_ahead._early) == {("t", "m1")}
    recall_ahead.discard("t")


async def test_partner_early_recall_uses_the_agent_selected_for_the_turn(monkeypatch):
    from core.config import OpenBoxConfig, PRODUCT_CHAT_MODEL

    partner_default = "openai/partner-default"
    override = "openai/partner-build"
    config = OpenBoxConfig(
        model=PRODUCT_CHAT_MODEL,
        memory={"retrieval_v2": True},
        partner_chat={"model": partner_default, "models": [{"id": partner_default}, {"id": override}],
                      "product_chat": False},
    )
    session = SimpleNamespace(id="s", user_id="u", workspace_id="w", project_id="p", kind="normal",
                              memory_policy="standard", agent="plan", model=partner_default, variant="high")
    message = SimpleNamespace(id="m", session_id="s", role="user", agent="plan", model=None, variant=None, parts=[])

    @asynccontextmanager
    async def session_db():
        yield SimpleNamespace(get=AsyncMock(return_value=session))

    def get_agent(name):
        assert name == "build"
        return SimpleNamespace(model=override)

    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr("db.base.get_db_session", session_db)
    monkeypatch.setattr("session.request_checkpoint.load_canonical_model_surface",
                        AsyncMock(return_value=SimpleNamespace(messages=[message])))
    monkeypatch.setattr("billing.partner.follows_partner_route", AsyncMock(return_value=True))
    monkeypatch.setattr("assistant.plans.agent_for_turn", AsyncMock(return_value="build"))
    monkeypatch.setattr("agent.loop.get_agent", get_agent)
    recall = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(recall_ahead, "recall", recall)
    entry = recall_ahead._Early(started=0)

    result = await recall_ahead._recall_claimed(entry, SimpleNamespace(user_id="u", session_id="s", run_id="r"), "m")

    assert result == {"items": []}
    assert entry.inputs.model_id == override
    assert recall.await_args.args[0] == entry.inputs
