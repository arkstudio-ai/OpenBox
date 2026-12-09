"""Task controls through real SQL, exact Driver races and the actual loop."""
import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from agent import inbox
from agent.driver import reserve_recovered_run, reserve_run
from agent.run_fence import RecoveredDriver
from assistant.commands import accept_task_command
from assistant.control import accept_control_command, recover_controls
from assistant.plugin import resume_claim
from assistant.policy import AssistantError
from assistant.scheduling import TaskSchedulingHeld
from db.base import get_db_session
from db.models.agent_driver import AgentDriverState
from db.models.agent_event import AgentEvent
from db.models.agent_inbox import AgentInboxItem
from db.models.assistant import AssistantCommand, AssistantTask, TaskResult, TaskSubmission
from db.models.message import Message
from db.models.workspace import WorkspaceMember
from tests.unit.event_log_parity import verify_agent_event_parity
from tests.unit.test_assistant_foundation import assistant_database  # noqa: F401
from tests.unit.test_assistant_steering import running, terminal, view


def control(args, action='pause', **changes):
    return {**{key: args[key] for key in ('user_id', 'workspace_id', 'main_id', 'task_id',
        'expected_revision', 'expected_run')}, 'idempotency_key': action, 'action': action, **changes}


async def paused(monkeypatch, *, unclaimed_steer=False):
    from agent import loop, processor
    from tests.unit.test_agent_loop_terminal_steps import _loop_config, _patch_real_loop_runtime
    args, created, lease, batch = await running()
    if unclaimed_steer:
        accepted = await accept_task_command(**args)
        args['expected_revision'] = accepted['task_revision']
    _patch_real_loop_runtime(monkeypatch, config=_loop_config(), process_step=processor.process_step)
    async def no_suggestions(*args, **kwargs):
        return None
    monkeypatch.setattr('agent.suggestions.generate_suggestions', no_suggestions)
    receipt = await accept_control_command(**control(args))
    assert receipt['observed_state'] == 'pausing' and lease.abort.is_set()
    await loop.run_loop(lease.session_id, lease.user_id, lease=lease)
    state = await view(args)
    assert state['task']['observed_state'] == 'paused'
    assert state['latest_result']['outcome'] == 'aborted'
    return args, created, lease, batch, receipt, state


async def test_pause_receipt_replays_before_freshness_without_adding_input(monkeypatch):
    args, created, lease, _, receipt, state = await paused(monkeypatch)
    assert state['task']['intent_revision'] == 1
    assert await accept_control_command(**control(args)) == receipt
    with pytest.raises(AssistantError) as conflict:
        await accept_control_command(**control(args, action='cancel', idempotency_key='pause'))
    assert conflict.value.code == 'ASSISTANT_COMMAND_CONFLICT'
    async with get_db_session() as db:
        for model, where in ((TaskSubmission, TaskSubmission.task_id == created['task_id']),
                             (AgentInboxItem, AgentInboxItem.session_id == lease.session_id)):
            assert await db.scalar(select(func.count()).select_from(model).where(where)) == 1
        command = await db.get(AssistantCommand, receipt['command_id'])
        assert command.state == 'applied' and command.receipt == receipt
        member = await db.get(WorkspaceMember, (args['workspace_id'], args['user_id']))
        member.status = 'removed'
    with pytest.raises(AssistantError) as revoked:
        await accept_control_command(**control(args))
    assert revoked.value.status == 403


@pytest.mark.parametrize('changed', ['run', 'generation', 'missing', 'revision'])
async def test_stale_control_cannot_interrupt_observed_or_replacement_run(changed):
    args, _, lease, _ = await running()
    request = control(args)
    if changed == 'revision': request['expected_revision'] = 1
    elif changed == 'missing': request['expected_run'] = None
    else:
        request['expected_run'] = {**request['expected_run'],
            'run_id' if changed == 'run' else 'generation': 'stale' if changed == 'run' else lease.generation + 1}
    try:
        with pytest.raises(AssistantError):
            await accept_control_command(**request)
        assert not lease.abort.is_set()
        async with get_db_session() as db:
            assert (await db.get(AgentDriverState, lease.session_id)).abort_requested_at is None
            assert (await db.get(AssistantTask, args['task_id'])).desired_state == 'running'
    finally:
        await lease.release()


async def test_concurrent_controls_change_revision_once():
    args, _, lease, _ = await running()
    try:
        values = await asyncio.gather(accept_control_command(**control(args)),
            accept_control_command(**control(args, 'cancel')), return_exceptions=True)
        assert len([r for r in values if isinstance(r, dict)]) == 1
        assert [r.code for r in values if isinstance(r, AssistantError)] == ['ASSISTANT_REVISION_CONFLICT']
    finally:
        await lease.release()


async def test_expired_running_marker_is_still_pausing():
    args, _, lease, _ = await running()
    await lease.preserve_for_recovery()
    receipt = await accept_control_command(**control(args))
    assert receipt['observed_state'] == 'pausing'
    with pytest.raises(AssistantError) as stopping:
        await accept_control_command(**control(args, 'resume', expected_revision=receipt['task_revision']))
    assert stopping.value.code == 'ASSISTANT_STILL_STOPPING'


async def test_cancel_unclaimed_inputs_preserves_claimed_and_completed_evidence(monkeypatch):
    args, created, lease, batch = await running()
    queued = await accept_task_command(**{**args, 'delivery': 'followup', 'expected_run': None})
    request = control(args, 'cancel', expected_revision=queued['task_revision'])
    receipt = await accept_control_command(**request)
    assert receipt['observed_state'] == 'canceling'
    assert (await inbox.get_inbox_item(queued['inbox_id'], user_id=lease.user_id)).state == 'canceled'
    assert (await inbox.get_inbox_item(created['inbox_id'], user_id=lease.user_id)).state == 'claimed'
    await terminal(lease, batch.messages[0].id)
    await lease.release(session_status='idle')
    result = await view(args)
    assert result['task']['observed_state'] == 'canceled'
    assert result['latest_result']['outcome'] == 'succeeded'
    assert result['latest_submission']['disposition'] == 'canceled'
    assert await accept_control_command(**request) == receipt
    with pytest.raises(TaskSchedulingHeld):
        await reserve_run(lease.session_id, lease.user_id)
    assert (await verify_agent_event_parity(lease.session_id, user_id=lease.user_id)).ok


async def test_resume_outbox_survives_wake_loss_and_continues_original_turn(monkeypatch):
    from agent import loop, processor
    args, created, old_lease, batch, _, state = await paused(monkeypatch)
    request = control(args, 'resume', expected_revision=state['task']['control_revision'], expected_run=None)
    receipt = await accept_control_command(**request)
    assert receipt['observed_state'] == 'resuming'
    with pytest.raises(TaskSchedulingHeld):
        await reserve_run(old_lease.session_id, old_lease.user_id)
    # Acceptance committed without a wake. A fresh scanner claims the same
    # Command once; no transport or process-local signal is needed.
    _, leases = await recover_controls(task_id=created['task_id'], launch=False)
    assert len(leases) == 1
    lease = leases[0]
    assert (await recover_controls(task_id=created['task_id'], launch=False))[1] == []
    calls = []
    async def provider(**kwargs):
        calls.append(kwargs)
        # The control instruction is this step's: it follows the history, outside the system message.
        reminder = kwargs['messages'][-1]['content']
        assert 'Platform control' in reminder and 'Control command ID: ' + receipt['command_id'] in reminder
        assert not any('Platform control' in s for s in kwargs['system'])
        yield {'type': 'text_delta', 'text': 'Original task continued'}
        yield {'type': 'finish', 'reason': 'stop', 'usage': {}}
    monkeypatch.setattr(processor, 'stream_llm', provider)
    try:
        await loop.run_loop(lease.session_id, lease.user_id, lease=lease)
        assert len(calls) == 1
        result = await view(args)
        assert result['task']['intent_revision'] == 1 and result['task']['observed_state'] == 'completed'
        assert result['latest_result']['generation'] > old_lease.generation
        async with get_db_session() as db:
            results = (await db.scalars(select(TaskResult).where(TaskResult.task_id == created['task_id']))).all()
            assert len(results) == 2
            assert all(r.consumed_inbox_ids == [created['inbox_id']] for r in results)
            assert await db.scalar(select(func.count()).select_from(Message).where(
                Message.session_id == lease.session_id, Message.role == 'user')) == 1
            assert await db.scalar(select(func.count()).select_from(TaskSubmission).where(
                TaskSubmission.task_id == created['task_id'])) == 1
        assert await accept_control_command(**request) == receipt
        parity = await verify_agent_event_parity(lease.session_id, user_id=lease.user_id)
        if not parity.projection_matches:
            from db.models.session import Session
            from session.event_append import _surface_snapshot_locked
            from tests.unit.event_log_parity import project_agent_events
            async with get_db_session() as db:
                events = (await db.scalars(select(AgentEvent).where(AgentEvent.session_id == lease.session_id)
                    .order_by(AgentEvent.sequence))).all()
                actual = await _surface_snapshot_locked(db, await db.get(Session, lease.session_id))
                import difflib, json
                assert project_agent_events(events) == actual, '\n'.join(difflib.unified_diff(
                    json.dumps(project_agent_events(events), indent=2).splitlines(), json.dumps(actual, indent=2).splitlines()))
        assert parity.ok, str(parity.model_dump())
    finally:
        await lease.release()


async def test_reserved_resume_recovery_ignores_the_old_aborted_answer(monkeypatch):
    from agent.extensions import read_run_continuation
    from agent.recovery import _trigger_state
    args, created, _, _, _, state = await paused(monkeypatch)
    await accept_control_command(**control(args, 'resume', expected_revision=state['task']['control_revision'], expected_run=None))
    _, leases = await recover_controls(task_id=created['task_id'], launch=False)
    lease = leases[0]
    async with get_db_session() as db:
        driver = await db.get(AgentDriverState, lease.session_id)
        record = RecoveredDriver(session_id=lease.session_id, user_id=lease.user_id, run_id=lease.run_id,
            generation=lease.generation, phase='reserved', trigger_message_id=driver.trigger_message_id)
    await lease.preserve_for_recovery()
    assert (await _trigger_state(record))[:2] == (True, None)
    recovered = await reserve_recovered_run(record, initial_phase='reserved')
    try:
        async with get_db_session() as db:
            event = await db.scalar(select(AgentEvent).where(AgentEvent.session_id == lease.session_id,
                AgentEvent.run_id == recovered.run_id, AgentEvent.kind == 'assistant.control.resumed'))
            assert event is not None and event.turn_id == record.trigger_message_id
            binding = await read_run_continuation(db, record.session_id, recovered.run_id, recovered.generation)
            assert binding.trigger_message_id == record.trigger_message_id
            assert binding.continuation_id == event.payload["command_id"]
            assert await read_run_continuation(db, record.session_id, recovered.run_id, record.generation) is None
    finally:
        await recovered.release()


async def test_resume_does_not_apply_expired_steering_or_leave_task_running(monkeypatch):
    from agent import loop, processor
    import json
    args, _, _, _, _, state = await paused(monkeypatch, unclaimed_steer=True)
    assert state['latest_submission']['disposition'] == 'not_applied'
    await accept_control_command(**control(args, 'resume', expected_revision=state['task']['control_revision'], expected_run=None))
    _, leases = await recover_controls(task_id=args['task_id'], launch=False)
    async def provider(**kwargs):
        assert args['prompt'] not in json.dumps(kwargs['messages'])
        yield {'type': 'text_delta', 'text': 'Original input only'}
        yield {'type': 'finish', 'reason': 'stop', 'usage': {}}
    monkeypatch.setattr(processor, 'stream_llm', provider)
    await loop.run_loop(leases[0].session_id, leases[0].user_id, lease=leases[0])
    current = await view(args)
    assert current['task']['observed_state'] == 'input_not_applied'
    assert current['latest_submission']['disposition'] == 'not_applied'
    assert current['latest_result']['outcome'] == 'succeeded'
    assert current['latest_result']['observed_intent_revision'] == 1 < current['task']['intent_revision']


async def test_pause_and_resume_never_rerun_already_completed_task():
    args, _, lease, batch = await running()
    await terminal(lease, batch.messages[0].id)
    await lease.release()
    state = await view(args)
    pause = await accept_control_command(**control(args, expected_revision=state['task']['control_revision'], expected_run=None))
    assert pause['observed_state'] == 'paused'
    resume = await accept_control_command(**control(args, 'resume', expected_revision=pause['task_revision'], expected_run=None))
    assert resume['observed_state'] == 'completed'
    assert (await recover_controls(task_id=args['task_id'], launch=False))[1] == []


async def test_explicit_resume_of_canceled_task_waits_for_new_input_and_never_replays_pause(monkeypatch):
    args, created, lease, _, _, state = await paused(monkeypatch)
    canceled = await accept_control_command(**control(args, 'cancel',
        expected_revision=state['task']['control_revision'], expected_run=None))
    assert canceled['observed_state'] == 'canceled'
    request = control(args, 'resume', expected_revision=canceled['task_revision'], expected_run=None)
    resumed = await accept_control_command(**request)
    assert resumed['execution_session_id'] == created['execution_session_id']
    assert resumed['desired_state'] == 'running' and resumed['observed_state'] == 'idle'
    assert resumed['requires_followup'] is True
    assert (await recover_controls(task_id=args['task_id'], launch=False))[1] == []
    assert await accept_control_command(**request) == resumed
    async with get_db_session() as db:
        assert (await db.get(AssistantCommand, resumed['command_id'])).state == 'applied'
        assert await db.scalar(select(func.count()).select_from(TaskSubmission).where(
            TaskSubmission.task_id == args['task_id'])) == 1
        assert (await db.get(AgentInboxItem, created['inbox_id'])).state == 'settled'
    new_input = await accept_task_command(**{**args, 'delivery': 'followup', 'expected_run': None,
        'expected_revision': resumed['task_revision'], 'prompt': 'Use my new shop photo; show the plan first'})
    assert new_input['task_id'] == created['task_id']
    new_lease = await reserve_run(lease.session_id, lease.user_id)
    try:
        batch = await inbox.claim_inbox_boundary(new_lease, step=1, include_next_turn=True)
        assert [item.id for item in batch.receipts] == [new_input['inbox_id']]
    finally:
        await new_lease.release()


async def test_canceled_resume_cannot_race_a_still_running_driver():
    args, _, lease, _ = await running()
    try:
        canceled = await accept_control_command(**control(args, 'cancel'))
        with pytest.raises(AssistantError) as blocked:
            await accept_control_command(**control(args, 'resume', expected_revision=canceled['task_revision']))
        assert blocked.value.code == 'ASSISTANT_STILL_STOPPING'
        assert (await view(args))['task']['desired_state'] == 'canceled'
    finally:
        await lease.release()


async def test_canceled_resume_preserves_revoked_continuation_and_unknown_effect_gate(monkeypatch):
    import assistant.control as controls
    args, _, _, _, _, state = await paused(monkeypatch)
    canceled = await accept_control_command(**control(args, 'cancel',
        expected_revision=state['task']['control_revision'], expected_run=None))
    async with get_db_session() as db:
        task = await db.get(AssistantTask, args['task_id'])
        task.continuation_policy = {'state': 'revoked', 'reason': 'task_canceled'}
    original = controls.unresolved_effect_locked
    async def unresolved(*_): return True
    monkeypatch.setattr(controls, 'unresolved_effect_locked', unresolved)
    with pytest.raises(AssistantError) as blocked:
        await accept_control_command(**control(args, 'resume', expected_revision=canceled['task_revision'], expected_run=None))
    assert blocked.value.code == 'ASSISTANT_EFFECT_UNRESOLVED'
    monkeypatch.setattr(controls, 'unresolved_effect_locked', original)
    await accept_control_command(**control(args, 'resume', expected_revision=canceled['task_revision'], expected_run=None))
    async with get_db_session() as db:
        assert (await db.get(AssistantTask, args['task_id'])).continuation_policy['state'] == 'revoked'


@pytest.mark.parametrize('metadata', [
    {'outcome_unknown': True}, {'recovery_code': 'tool_outcome_unknown'}, {'execution_outcome': 'unknown'},
])
async def test_unknown_tool_outcome_blocks_resume_without_new_command(monkeypatch, metadata):
    from db.models.part import Part
    from core.identifier import generate_id
    args, _, lease, _, _, state = await paused(monkeypatch)
    async with get_db_session() as db:
        db.add(Part(id=generate_id(), session_id=lease.session_id, user_id=lease.user_id,
            message_id=state['latest_result']['result_message_id'], type='tool',
            data={'type': 'tool', 'status': 'error', 'metadata': metadata}, created_at=datetime.now(timezone.utc)))
    await recover_controls(task_id=args['task_id'], launch=False)
    with pytest.raises(AssistantError) as blocked:
        await accept_control_command(**control(args, 'resume', expected_revision=state['task']['control_revision'], expected_run=None))
    assert blocked.value.code == 'ASSISTANT_EFFECT_UNRESOLVED'
    assert (await view(args))['task']['desired_state'] == 'paused'


async def paused_with_parked_outcome(monkeypatch, adapter):
    """A lost desktop response, a pause, then recovery parks it in manual_review."""
    from agent import effect_ledger as effects, loop, processor
    from tests.unit.test_agent_loop_terminal_steps import _loop_config, _patch_real_loop_runtime
    args, _, lease, _ = await running()
    run = effects.EffectRunFence(lease.session_id, lease.user_id, lease.run_id, lease.generation)
    prepared = await effects.prepare_effect(run, adapter=adapter, provider='wuying', operation='tool_execute',
        logical_key='lost-response', request_payload={'command': 'fixture'})
    claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, run)
    await effects.mark_effect_submitting(claim)
    await effects.record_effect_outcome_unknown(claim, error={'code': 'sandbox_result_uncertain'})
    _patch_real_loop_runtime(monkeypatch, config=_loop_config(), process_step=processor.process_step)
    async def no_suggestions(*args, **kwargs):
        return None
    monkeypatch.setattr('agent.suggestions.generate_suggestions', no_suggestions)
    await accept_control_command(**control(args))
    await loop.run_loop(lease.session_id, lease.user_id, lease=lease)
    # No adapter can query what a desktop operation did: recovery parks it.
    assert await effects.recover_effect_once(prepared.snapshot.effect_id) == 'manual_review'
    await recover_controls(task_id=args['task_id'], launch=False)
    state = await view(args)
    assert state['task']['observed_state'] == 'effect_unknown'
    return args, lease, prepared.snapshot.effect_id, state


@pytest.mark.parametrize('adapter', ['sandbox_tool', 'provider_fixture'])
async def test_owner_acknowledgment_releases_parked_desktop_outcomes_for_resume(monkeypatch, adapter):
    from core.identifier import generate_id
    from db.models.external_effect import ExternalEffect, ExternalEffectEvidence
    from db.models.part import Part
    from tests.unit.test_assistant_api import client_for
    args, lease, effect_id, state = await paused_with_parked_outcome(monkeypatch, adapter)
    async with get_db_session() as db:
        # A transcript-level unknown outcome (stream lost, process restart).
        db.add(Part(id=generate_id(), session_id=lease.session_id, user_id=lease.user_id,
            message_id=state['latest_result']['result_message_id'], type='tool',
            data={'type': 'tool', 'status': 'error', 'metadata': {'outcome_unknown': True}},
            created_at=datetime.now(timezone.utc)))
    revision = state['task']['control_revision']
    with pytest.raises(AssistantError) as blocked:
        await accept_control_command(**control(args, 'resume', expected_revision=revision, expected_run=None))
    assert blocked.value.code == 'ASSISTANT_EFFECT_UNRESOLVED'
    assert f"/api/assistant/tasks/{args['task_id']}/effects/acknowledge" in str(blocked.value)
    path = f"/api/assistant/tasks/{args['task_id']}/effects/acknowledge"
    body = {'idempotency_key': 'checked-desktop', 'expected_revision': revision}
    async with client_for(args['user_id'], args['workspace_id'], monkeypatch) as client:
        assert (await client.post(path, json={**body, 'extra': True})).status_code == 422
        response = await client.post(path, json=body)
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert (await client.post(path, json=body)).json() == receipt
        conflict = await client.post(path, json={**body, 'expected_revision': revision + 1})
        assert conflict.status_code == 409 and conflict.json()['detail']['code'] == 'ASSISTANT_COMMAND_CONFLICT'
    assert receipt['acknowledged_tool_outcomes'] == 1
    async with get_db_session() as db:
        row = await db.get(ExternalEffect, effect_id)
        command = await db.get(AssistantCommand, receipt['command_id'])
        evidence = list((await db.scalars(select(ExternalEffectEvidence).where(
            ExternalEffectEvidence.effect_id == effect_id).order_by(ExternalEffectEvidence.sequence))).all())
    assert command.action == 'task_acknowledge_effects' and command.state == 'applied'
    if adapter == 'provider_fixture':
        # Only desktop adapters without a provider query are released here; a
        # reconcilable provider (image_gen) keeps its own path and still blocks.
        assert receipt['acknowledged_effects'] == 0 and receipt['remaining_unresolved'] is True
        assert receipt['observed_state'] == 'effect_unknown' and row.state == 'manual_review'
        with pytest.raises(AssistantError) as still:
            await accept_control_command(**control(args, 'resume', expected_revision=receipt['task_revision'],
                expected_run=None, idempotency_key='resume-after-ack'))
        assert still.value.code == 'ASSISTANT_EFFECT_UNRESOLVED'
        return
    assert receipt['acknowledged_effects'] == 1 and receipt['remaining_unresolved'] is False
    assert receipt['observed_state'] == 'paused' and receipt['task_revision'] > revision
    assert row.state == 'failed' and row.last_error == {'code': 'acknowledged_unverified'}
    assert evidence[-1].phase == 'acknowledged'
    assert evidence[-1].evidence['actor_user_id'] == args['user_id']
    assert evidence[-1].evidence['command_id'] == receipt['command_id']
    assert evidence[-1].evidence['previous_error']['code'] == 'reconciler_unavailable'
    resumed = await accept_control_command(**control(args, 'resume', expected_revision=receipt['task_revision'],
        expected_run=None, idempotency_key='resume-after-ack'))
    assert resumed['observed_state'] == 'resuming'
    async with get_db_session() as db:
        # The synthetic Part above has no Event; the acknowledgment's own
        # audit Event must leave the canonical log projectable.
        await db.delete(await db.get(Part, command.source_ref['acknowledged_part_ids'][0]))
    assert (await verify_agent_event_parity(lease.session_id, user_id=lease.user_id)).ok


async def test_acknowledgment_waits_for_live_runs_and_is_owner_scoped(monkeypatch):
    from assistant.control import acknowledge_effects
    args, _, lease, _ = await running()
    request = {key: args[key] for key in ('user_id', 'workspace_id', 'main_id', 'task_id')}
    try:
        with pytest.raises(AssistantError) as live:
            await acknowledge_effects(**request, idempotency_key='too-early', expected_revision=args['expected_revision'])
        assert live.value.code == 'ASSISTANT_STILL_STOPPING'
        with pytest.raises(AssistantError) as other:
            await acknowledge_effects(**{**request, 'task_id': 'someone-elses-task'},
                idempotency_key='foreign', expected_revision=1)
        assert other.value.status == 404
    finally:
        await lease.release()


async def test_pause_and_abort_request_roll_back_together(monkeypatch):
    import assistant.control as service
    args, _, lease, _ = await running()
    original = service.append_agent_event_locked
    async def fail(*a, **kw):
        await original(*a, **kw)
        raise RuntimeError('before commit')
    monkeypatch.setattr(service, 'append_agent_event_locked', fail)
    try:
        with pytest.raises(RuntimeError, match='before commit'):
            await accept_control_command(**control(args))
        async with get_db_session() as db:
            assert (await db.get(AssistantTask, args['task_id'])).desired_state == 'running'
            assert (await db.get(AgentDriverState, lease.session_id)).abort_requested_at is None
            assert not await db.scalar(select(AssistantCommand.id).where(AssistantCommand.target_id == args['task_id'],
                AssistantCommand.action == 'task_pause'))
        assert not lease.abort.is_set()
    finally:
        monkeypatch.setattr(service, 'append_agent_event_locked', original)
        await lease.release()


async def test_cancel_reconciles_descendant_runs_and_unclaimed_inputs():
    from session.session import create_session
    args, _, lease, batch = await running()
    child = await create_session(user_id=lease.user_id, workspace_id=args['workspace_id'], parent_id=lease.session_id)
    queued = await inbox.accept_inbox_item(session_id=child.id, user_id=lease.user_id, delivery='followup',
        prompt='Unclaimed child input', origin='human', origin_ref={'actor_user_id': lease.user_id})
    child_lease = await reserve_run(child.id, lease.user_id)
    try:
        receipt = await accept_control_command(**control(args, 'cancel'))
        assert child_lease.abort.is_set() and receipt['observed_state'] == 'canceling'
        await terminal(lease, batch.messages[0].id)
        await lease.release()
        assert (await view(args))['task']['observed_state'] == 'canceling'
        await child_lease.release()
        await recover_controls(task_id=args['task_id'], launch=False)
        assert (await inbox.get_inbox_item(queued.id, user_id=lease.user_id)).state == 'canceled'
        assert (await view(args))['task']['observed_state'] == 'canceled'
        with pytest.raises(TaskSchedulingHeld):
            await reserve_run(child.id, lease.user_id)
    finally:
        await lease.release()
        await child_lease.release()


async def test_http_control_receipt_and_conflict_are_actor_bound(monkeypatch):
    from tests.unit.test_assistant_api import client_for
    args, _, lease, _ = await running()
    async def no_wake(**kwargs):
        return 0, []
    monkeypatch.setattr('assistant.control.recover_controls', no_wake)
    body = {'idempotency_key': 'http-pause', 'action': 'pause', 'expected_revision': 2, 'expected_run': args['expected_run']}
    try:
        async with client_for(args['user_id'], args['workspace_id'], monkeypatch) as client:
            path = f"/api/assistant/tasks/{args['task_id']}/commands"
            first = await client.post(path, json=body)
            assert first.status_code == 202 and 'inbox_id' not in first.json()
            assert (await client.post(path, json=body)).json() == first.json()
            invalid = await client.post(path, json={**body, 'input': {'text': 'Not a control', 'delivery': 'followup'}})
            assert invalid.status_code == 422
            stale = await client.post(path, json={**body, 'idempotency_key': 'other-device', 'action': 'cancel'})
            assert stale.status_code == 409
            assert stale.json()['detail']['current_task']['desired_state'] == 'paused'
            command = await client.get('/api/assistant/commands/' + first.json()['command_id'])
            assert command.json()['receipt'] == first.json() and command.json()['state'] == 'accepted'
    finally:
        await lease.release()


async def test_held_legacy_rest_ws_and_planning_do_not_mutate_inputs(monkeypatch):
    from api import sessions, ws
    from fastapi import BackgroundTasks
    from command.command import CommandInfo
    args, _, lease, _ = await running()
    await accept_control_command(**control(args))
    actor = {'user_id': args['user_id'], 'workspace_id': args['workspace_id']}
    async def template(*args): return CommandInfo('test', 'test', 'build', 'test')
    monkeypatch.setattr('command.command.get_command', template)
    async def resolve(*args): return 'No new input'
    monkeypatch.setattr('command.command.execute_command', resolve)
    operations = [
        lambda: sessions.abort_session(lease.session_id, actor),
        lambda: sessions.accept_plan(lease.session_id, actor),
        lambda: sessions.reject_plan(lease.session_id, actor),
        lambda: sessions.summarize_session(lease.session_id, BackgroundTasks(), actor),
        lambda: sessions.execute_command(lease.session_id, sessions.CommandBody(command='test'), actor),
        lambda: ws._handle_client_message(lease.user_id, 'user', {'type': 'session.abort', 'sessionId': lease.session_id}),
    ]
    try:
        for operation in operations:
            with pytest.raises(TaskSchedulingHeld):
                await operation()
        async with get_db_session() as db:
            assert await db.scalar(select(func.count()).select_from(Message).where(Message.session_id == lease.session_id)) == 1
            assert await db.scalar(select(func.count()).select_from(AgentInboxItem).where(AgentInboxItem.session_id == lease.session_id)) == 1
    finally:
        await lease.release()


async def test_resume_claim_and_command_application_roll_back_atomically(monkeypatch):
    import assistant.control as controls
    args, created, _, _, _, state = await paused(monkeypatch)
    receipt = await accept_control_command(**control(args, 'resume', expected_revision=state['task']['control_revision'], expected_run=None))
    original = controls._bind_resume_locked
    async def fail(*a, **kw):
        await original(*a, **kw)
        raise RuntimeError('before driver commit')
    monkeypatch.setattr(controls, '_bind_resume_locked', fail)
    with pytest.raises(RuntimeError, match='before driver commit'):
        await reserve_run(created['execution_session_id'], args['user_id'], claims=(resume_claim(receipt['command_id']),))
    async with get_db_session() as db:
        assert (await db.get(AgentDriverState, created['execution_session_id'])).phase == 'idle'
        assert (await db.get(AssistantCommand, receipt['command_id'])).state == 'accepted'
        assert not await db.scalar(select(AgentEvent.id).where(AgentEvent.session_id == created['execution_session_id'],
            AgentEvent.kind == 'assistant.control.resumed'))
    monkeypatch.setattr(controls, '_bind_resume_locked', original)
    # Two independent workers racing the same accepted outbox own one run.
    values = await asyncio.gather(*[recover_controls(task_id=args['task_id'], launch=False) for _ in range(2)])
    leases = [lease for _, group in values for lease in group]
    assert len(leases) == 1
    await leases[0].release()


async def test_revoked_resume_is_blocked_without_dispatch_and_requires_explicit_retry(monkeypatch):
    args, created, _, _, _, state = await paused(monkeypatch)
    receipt = await accept_control_command(**control(args, 'resume', expected_revision=state['task']['control_revision'], expected_run=None))
    async with get_db_session() as db:
        (await db.get(WorkspaceMember, (args['workspace_id'], args['user_id']))).status = 'removed'
    assert (await recover_controls(task_id=args['task_id'], launch=False))[1] == []
    async with get_db_session() as db:
        command = await db.get(AssistantCommand, receipt['command_id'])
        task = await db.get(AssistantTask, args['task_id'])
        assert command.state == 'blocked' and command.receipt == receipt
        assert task.desired_state == 'paused' and task.observed_state == 'resume_blocked'
        assert (await db.get(AgentDriverState, created['execution_session_id'])).phase == 'idle'
        (await db.get(WorkspaceMember, (args['workspace_id'], args['user_id']))).status = 'active'
    current = await view(args)
    assert current['latest_control']['state'] == 'blocked'
    assert (await recover_controls(task_id=args['task_id'], launch=False))[1] == []


async def test_control_tool_requires_original_human_and_persisted_exact_call():
    from assistant.commands import ToolSource
    from models.message import ToolPartData, ToolStatus
    from session.session import create_assistant_message, save_part
    args, _, lease, _ = await running()
    main_id, owner = args['main_id'], args['user_id']
    await inbox.accept_inbox_item(session_id=main_id, user_id=owner, delivery='followup', prompt='Pause this task',
        origin='human', origin_ref={'actor_user_id': owner})
    main_lease = await reserve_run(main_id, owner)
    try:
        batch = await inbox.claim_inbox_boundary(main_lease, step=1, include_next_turn=True)
        fence = (main_id, main_lease.run_id, main_lease.generation)
        message = await create_assistant_message(main_id, batch.messages[0].id, agent='assistant',
            model_id='test/model', user_id=owner, run_fence=fence)
        part = ToolPartData(tool='tasks.pause', canonical_tool_id='tasks.pause', call_id='control-call',
            wire_tool_name='tasks_pause', provider_binding_digest='b'*64, provider_dialect='openai', stream_seq=0,
            status=ToolStatus.RUNNING, input={}, session_id=main_id, message_id=message.id)
        await save_part(part, is_new=True, user_id=owner, run_fence=fence)
        source = ToolSource(part.id, main_lease.run_id, main_lease.generation, (batch.messages[0].id,))
        with pytest.raises(AssistantError) as forged:
            await accept_control_command(**control(args), source=ToolSource('missing', source.run_id, source.generation, source.source_message_ids))
        assert forged.value.code == 'ASSISTANT_CALL_UNVERIFIED'
        with pytest.raises(AssistantError) as fabricated_human:
            await accept_control_command(**control(args), source=ToolSource(part.id, source.run_id, source.generation, (message.id,)))
        assert fabricated_human.value.code == 'ASSISTANT_SOURCE_UNVERIFIED'
        receipt = await accept_control_command(**control(args), source=source)
        assert receipt['observed_state'] == 'pausing'
        assert await accept_control_command(**control(args, idempotency_key='model-key-ignored'), source=source) == receipt
    finally:
        await main_lease.release()
        await lease.release()


async def test_report_only_runtime_cannot_offer_any_task_control():
    from assistant.reporting import REPORT_TOOLS
    from assistant.runtime import authorize_assistant_tool
    from tests.unit.test_assistant_results import result_ready
    from assistant.results import deliver_task_result
    from tool.framework.tool import ToolContext
    assert not {'tasks.pause', 'tasks.resume', 'tasks.cancel'} & REPORT_TOOLS
    owner, workspace, main, task, execution_lease, _ = await result_ready()
    await execution_lease.release()
    async with get_db_session() as db:
        result = await db.scalar(select(TaskResult).where(TaskResult.task_id == task['task_id']))
    await deliver_task_result(result.id)
    lease = await reserve_run(main.id, owner)
    try:
        await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)
        ctx = ToolContext(session_id=main.id, user_id=owner, workspace_id=workspace,
            run_id=lease.run_id, run_generation=lease.generation)
        for operation in ('tasks.pause', 'tasks.resume', 'tasks.cancel'):
            with pytest.raises(AssistantError) as forbidden:
                await authorize_assistant_tool(ctx, operation, {'task_id': task['task_id']})
            assert forbidden.value.code == 'ASSISTANT_TOOL_FORBIDDEN'
    finally:
        await lease.release()


async def test_periodic_control_scan_rotates_without_rewriting_last_changed(monkeypatch):
    """The card shows updated_at as "last changed"; a quiet scan must not move it."""
    from datetime import timedelta
    import assistant.control as controls
    from tests.unit.test_assistant_commands import setup_task
    owner, _, workspace, main, create = await setup_task()
    ids = [(await accept_task_command(**{**create, 'idempotency_key': f'create-{n}', 'prompt': f'Report {n}'}))['task_id']
           for n in range(3)]
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    async with get_db_session() as db:
        for task in (await db.scalars(select(AssistantTask).where(AssistantTask.id.in_(ids)))).all():
            task.desired_state, task.observed_state, task.updated_at = 'paused', 'effect_unknown', stamp
    async def unresolved(*_args, **_kwargs):
        return True
    monkeypatch.setattr(controls, 'unresolved_effect_locked', unresolved)
    monkeypatch.setattr(controls, '_CONTROL_SCAN_AFTER', None)
    seen = []
    original = controls.converge_locked
    async def record(db, task, execution):
        seen.append(task.id)
        return await original(db, task, execution)
    monkeypatch.setattr(controls, 'converge_locked', record)
    ordered = sorted(ids)
    mine = []
    for _ in range(50):
        await recover_controls(launch=False, limit=2)
        mine = [task_id for task_id in seen if task_id in ordered]
        if len(mine) >= 6:
            break
    # Scans of two cover every task, in turn, and come back round. A shared
    # PostgreSQL test database also holds other tests' tasks; they take turns too.
    assert mine[:6] == [ordered[0], ordered[1], ordered[2], ordered[0], ordered[1], ordered[2]]
    async with get_db_session() as db:
        rows = (await db.scalars(select(AssistantTask).where(AssistantTask.id.in_(ids)))).all()
        assert {row.observed_state for row in rows} == {'effect_unknown'}
        assert all(abs((row.updated_at.replace(tzinfo=timezone.utc) if row.updated_at.tzinfo is None
                        else row.updated_at) - stamp) < timedelta(seconds=1) for row in rows)
