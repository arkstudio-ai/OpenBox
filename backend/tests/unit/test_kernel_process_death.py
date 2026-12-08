"""Process death at durable boundaries. Only the provider transport is simulated."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest
from sqlalchemy import select, update

from agent import driver, effect_ledger as effects
from db.base import Base, close_engine, get_db_session, init_engine
from db.models.agent_driver import AgentDriverState
from db.models.agent_event import AgentEvent
from db.models.external_effect import ExternalEffect
from db.models.message import Message
from db.models.part import Part
from tests.unit.test_effect_ledger import _expire_claim, _prepare, _seed, reconciling


pytestmark = pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="requires POSIX process death")
BACKEND = Path(__file__).resolve().parents[2]


def _provider_call(directory, **payload):
    # Out-of-process evidence survives even when the application transaction rolls back.
    with (directory / "provider.jsonl").open("a") as f:
        print(json.dumps(payload), file=f)


def _die():
    os.kill(os.getpid(), signal.SIGKILL)
    raise AssertionError("SIGKILL returned")


async def _model_worker(directory):
    from agent import loop, processor
    from tests.unit.test_agent_loop_terminal_steps import _loop_config, _patch_real_loop_runtime, _seed_session

    config = _loop_config()
    user, _, session, _, lease = await _seed_session(model=config.model, output_format=None)

    async def provider(*, ctx, model_id, **_kwargs):
        _provider_call(directory, session=ctx.session_id, message=ctx.message_id, model=model_id)
        _die()
        yield  # implement the streaming transport protocol

    with pytest.MonkeyPatch.context() as patch:
        _patch_real_loop_runtime(patch, config=config, process_step=processor.process_step)
        patch.setattr(processor, "stream_llm", provider)
        await loop.run_loop(session, user_id=user, lease=lease)


async def _effect_worker(directory, boundary):
    _, project, _, _, fence = await _seed("crash")
    intent = await _prepare(fence, project, adapter="crash-test")
    if boundary == "prepared":
        _die()
    claim = await effects.claim_effect_for_dispatch(intent.snapshot.effect_id, fence)
    await effects.mark_effect_submitting(claim)
    await effects.assert_effect_dispatchable(claim)
    _provider_call(directory, effect=claim.effect_id, handle="job-1")
    if boundary == "sent":
        _die()
    await effects.record_effect_accepted(claim, provider_handle="job-1", receipt={"status": "accepted"})
    if boundary == "committed":
        await effects.settle_effect(claim, state="succeeded", receipt={"status": "done"},
                                    projection={"asset": "job-1"})
        _die()

    async def crash_in_transaction(db, row, _projection):
        row.safe_context = {"partial": True}
        await db.flush()
        _die()

    await effects.settle_effect(claim, state="succeeded", receipt={"status": "done"},
                                projection={"asset": "job-1"}, projector=crash_in_transaction)


async def _worker(directory, boundary):
    from agent.extensions import use
    from kernel_plugins import production_extensions
    init_engine(f"sqlite+aiosqlite:///{directory / 'kernel.db'}")
    with use(production_extensions()):
        if boundary == "model":
            await _model_worker(directory)
        elif boundary == "approval":
            from tests.unit.test_durable_approvals import approval_worker
            await approval_worker(directory)
        else:
            await _effect_worker(directory, boundary)


@pytest.fixture
async def killed_worker(tmp_path, ensure_test_db):
    await close_engine()
    engine = init_engine(f"sqlite+aiosqlite:///{tmp_path / 'kernel.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async def run(boundary):
            env = {**os.environ, "OPENBOX_CONFIG_DISCOVERY": "off", "PYTHON_DOTENV_DISABLED": "1",
                   "LITELLM_MODE": "PRODUCTION", "TRAJECTORY_RECORDING_ENABLED": "false"}
            for key in ("OPENBOX_CONFIG", "OPENBOX_CONFIG_CONTENT", "OPENAGENT_CONFIG", "OPENAGENT_CONFIG_CONTENT"):
                env.pop(key, None)
            child = await asyncio.to_thread(
                subprocess.run, [sys.executable, "-m", __name__, str(tmp_path), boundary], cwd=BACKEND,
                env=env, capture_output=True, text=True, timeout=60,
            )
            assert child.returncode == -signal.SIGKILL, child.stderr[-4000:]
            if boundary == "prepared":
                assert not (tmp_path / "provider.jsonl").exists()
                return None
            [request] = (tmp_path / "provider.jsonl").read_text().splitlines()
            return json.loads(request)

        yield run
    finally:
        await close_engine()


async def _expire_driver(session):
    # Advance only the persisted lease deadline, after the separate worker is dead.
    async with get_db_session() as db:
        await db.execute(update(AgentDriverState).where(AgentDriverState.session_id == session)
                         .values(lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))


async def test_model_dispatched_before_first_token(killed_worker):
    from agent.recovery_service import recover_agent_work_once
    call = await killed_worker("model")
    async with get_db_session() as db:
        checkpoint = (await db.scalars(select(AgentEvent).where(AgentEvent.kind == "model.requested"))).one()
        assert (checkpoint.session_id, checkpoint.message_id, checkpoint.payload["model_id"]) == (
            call["session"], call["message"], call["model"])
        owner = await db.get(AgentDriverState, call["session"])
        assert (checkpoint.run_id, checkpoint.generation) == (owner.run_id, owner.generation)
    await _expire_driver(call["session"])
    result = await recover_agent_work_once()
    assert result.repaired_sessions == 1 and result.resumed_prompts == 0
    async with get_db_session() as db:
        message = await db.get(Message, call["message"])
        assert message.finish == "aborted"
        kinds = list(await db.scalars(select(Part.type).where(Part.message_id == message.id)))
        assert sorted(kinds) == ["step-finish", "step-start"]
    assert not (await recover_agent_work_once()).changed


async def test_cold_worker_can_take_over_an_unsent_request(killed_worker):
    await killed_worker("prepared")
    async with get_db_session() as db:
        effect_id = (await db.scalars(select(ExternalEffect.id))).one()
    original = await effects.get_effect(effect_id)
    assert original.state == "prepared" and original.attempt_count == 0
    await _expire_driver(original.session_id)
    [owner] = await driver.recover_expired_driver_records()
    lease = await driver.reserve_recovered_run(owner, initial_phase="reserved")
    try:
        fence = effects.EffectRunFence(original.session_id, original.tenant_id, lease.run_id, lease.generation)
        resumed = await _prepare(fence, original.project_id, adapter=original.adapter)
        assert resumed.snapshot.idempotency_key == original.idempotency_key
        claim = await effects.claim_effect_for_dispatch(effect_id, fence)
        await effects.mark_effect_submitting(claim)
        await effects.assert_effect_dispatchable(claim)
        with pytest.raises(effects.EffectNotDispatchableError):
            await effects.claim_effect_for_dispatch(effect_id, fence)
    finally:
        await lease.release(session_status="idle")


async def test_committed_result_survives_death_before_tool_returns(killed_worker):
    request = await killed_worker("committed")
    before = await effects.get_effect(request["effect"])
    assert before.state == "succeeded" and before.attempt_count == 1
    await _expire_driver(before.session_id)
    [owner] = await driver.recover_expired_driver_records()
    lease = await driver.reserve_recovered_run(owner, initial_phase="reserved")
    try:
        fence = effects.EffectRunFence(before.session_id, before.tenant_id, lease.run_id, lease.generation)
        resumed = await _prepare(fence, before.project_id, adapter=before.adapter)
        assert resumed.snapshot.projection == {"asset": request["handle"]}
        assert resumed.snapshot.provider_receipt == {"status": "done"}
        assert await effects.recover_effect_once(before.effect_id) == "stale"
        with pytest.raises(effects.EffectNotDispatchableError):
            await effects.claim_effect_for_dispatch(before.effect_id, fence)
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("boundary", ["sent", "projecting"])
async def test_external_send_survives_process_death(killed_worker, boundary):
    request = await killed_worker(boundary)
    effect_id = request["effect"]
    before = await effects.get_effect(effect_id)
    assert before.state == ("submitting" if boundary == "sent" else "accepted")
    assert before.projection is None and "partial" not in before.safe_context
    assert before.provider_receipt == (None if boundary == "sent" else {"status": "accepted"})
    await _expire_driver(before.session_id)
    [owner] = await driver.recover_expired_driver_records()
    await _expire_claim(effect_id)
    queries = []

    class Provider:
        can_reconcile_without_handle = False

        async def reconcile(self, effect):
            queries.append(effect.provider_handle)
            return effects.ReconcileDecision(state="succeeded", projection={"asset": effect.provider_handle})

    with reconciling(before.adapter, Provider()):
        await effects.recover_effect_once(effect_id)
        assert await effects.recover_effect_once(effect_id) == "stale"
    after = await effects.get_effect(effect_id)
    assert after.attempt_count == 1
    if boundary == "sent":
        assert after.state == "manual_review" and queries == []
    else:
        assert queries == [request["handle"]]
        assert after.state == "succeeded" and after.projection == {"asset": request["handle"]}
    lease = await driver.reserve_recovered_run(owner, initial_phase="reserved")
    try:
        fence = effects.EffectRunFence(before.session_id, before.tenant_id, lease.run_id, lease.generation)
        intent = await _prepare(fence, before.project_id, adapter=before.adapter)
        assert intent.snapshot.effect_id == effect_id
        with pytest.raises(effects.EffectNotDispatchableError):
            await effects.claim_effect_for_dispatch(effect_id, fence)
    finally:
        await lease.release(session_status="idle")


if __name__ == "__main__":
    asyncio.run(_worker(Path(sys.argv[1]), sys.argv[2]))
