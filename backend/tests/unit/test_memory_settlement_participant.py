"""Memory's settlement-time receipt runs inside the kernel's Inbox settlement transaction.

docs/kernel-refactor/memory-stage2-3.md: ``agent.inbox.settle_claimed_inbox_items``
calls the registered ``SettlementParticipant``s where it used to call
``memory.jobs.record_completion_locked``. The receipt, and the mark of a turn
said while saving was paused, commit with the settlement or not at all, with
or without the memory feature plugin.
"""
import pytest
from sqlalchemy import func, select

from agent import extensions as ext
from agent import inbox
from core import config as runtime_config
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.memory_pipeline import MemoryExtractionJob, MemoryTurnCompletion
from memory import settings
from tests.unit.test_memory_pipeline import _finish_turn, _seed, pipeline_database  # noqa: F401
from tests.unit.test_memory_plugin import with_memory, without_memory_feature


async def _count(model, seed, **where):
    async with get_db_session() as db:
        query = select(func.count(model.id)).where(model.session_id == seed[3])
        for key, value in where.items():
            query = query.where(getattr(model, key) == value)
        return await db.scalar(query)


class Observer:
    """A participant registered after memory's: it sees the same transaction, after memory wrote."""

    name = "test.observer"

    def __init__(self, fail=False):
        self.fail = fail
        self.seen = []

    async def settled_locked(self, db, settlement):
        receipts = await db.scalar(select(func.count(MemoryTurnCompletion.id)).where(
            MemoryTurnCompletion.session_id == settlement.session.id))
        claimed = await db.scalar(select(func.count(AgentInboxItem.id)).where(
            AgentInboxItem.session_id == settlement.session.id, AgentInboxItem.state == "claimed"))
        self.seen.append({"in_transaction": db.in_transaction(), "receipts": receipts, "claimed": claimed,
                          "turn_completed": settlement.turn_completed, "outcome": settlement.outcome,
                          "rows": len(settlement.inbox_rows)})
        if self.fail:
            raise RuntimeError("participant refused")


class ObservingPlugin:
    name = "test.settlement"

    def __init__(self, observer):
        self.observer = observer

    def register(self, registry):
        registry.add_settlement_participant(self.observer)


def test_memory_cleanup_registers_the_receipt_with_or_without_the_feature():
    assert [p.name for p in with_memory().settlement_participants] == ["memory.extraction_receipt"]
    assert [p.name for p in without_memory_feature().settlement_participants] == ["memory.extraction_receipt"]


@pytest.mark.asyncio
async def test_the_receipt_is_written_in_the_settlement_transaction(monkeypatch):
    seed = await _seed(monkeypatch)
    observer = Observer()
    with ext.use(with_memory().add(ObservingPlugin(observer))):
        await _finish_turn(seed)
    # The later participant saw memory's receipt and the settled rows before commit.
    assert observer.seen == [{"in_transaction": True, "receipts": 1, "claimed": 0, "turn_completed": True,
                              "outcome": "succeeded", "rows": 1}]
    assert await _count(MemoryTurnCompletion, seed) == 1
    assert await _count(MemoryExtractionJob, seed) == 1


@pytest.mark.asyncio
async def test_a_failing_participant_rolls_the_settlement_and_the_receipt_back(monkeypatch):
    seed = await _seed(monkeypatch)
    observer = Observer(fail=True)
    with ext.use(with_memory().add(ObservingPlugin(observer))):
        with pytest.raises(RuntimeError, match="participant refused"):
            await _finish_turn(seed, release=False)
    assert observer.seen and observer.seen[0]["receipts"] == 1
    assert await _count(MemoryTurnCompletion, seed) == 0
    assert await _count(AgentInboxItem, seed, state="claimed") == 1


@pytest.mark.asyncio
async def test_an_incomplete_turn_records_no_receipt(monkeypatch):
    seed = await _seed(monkeypatch)
    await _finish_turn(seed, turn_completed=False)
    assert await _count(MemoryTurnCompletion, seed) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [with_memory, without_memory_feature])
async def test_paused_saving_is_recorded_at_settlement_with_or_without_the_feature(monkeypatch, registered):
    seed = await _seed(monkeypatch)
    runtime_config.get_config().memory.automatic_knowledge = True
    await settings.update_settings(seed[0], session_id=seed[3], session_paused=True)
    with ext.use(registered()):
        await _finish_turn(seed, text="我对菠萝过敏。")
    # Never-to-extract, recorded in the same transaction: resuming cannot revive it.
    assert await _count(MemoryExtractionJob, seed, state="CANCELLED") == 1
    assert await _count(MemoryExtractionJob, seed, state="PENDING") == 0


@pytest.mark.asyncio
async def test_without_any_participant_settlement_still_commits(monkeypatch):
    seed = await _seed(monkeypatch)
    with ext.use(ext.KernelExtensions()):
        await _finish_turn(seed)
    assert await _count(AgentInboxItem, seed, state="settled") == 1
    assert await _count(MemoryTurnCompletion, seed) == 0
