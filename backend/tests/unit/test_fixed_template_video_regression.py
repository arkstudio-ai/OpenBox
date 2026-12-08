"""Replay the nine-cut video trace with synthetic jobs and media identities."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from agent.extensions import plugin_state, set_plugin_state
from light import fixed_template, production_form
from tool.framework.tool import ToolContext, ToolResult
from video.tools import compose as video_compose, music_search, production as video_production, set_guided_video_render


CUTS = [(0, 2.64), (2.64, 6.12), (6.12, 9.32), (9.32, 11.44), (11.44, 15.44),
        (15.44, 17.12), (17.12, 22.28), (22.28, 25.8), (25.8, 30)]


@pytest.fixture
def render():
    session_id = 's_' + uuid4().hex
    prefix = f'light:{session_id}:9'
    form = production_form.initial_form('video', 'Shop', 'Produce a short ad')
    tags = [f'take_{number}' for number in range(1, 10)]
    steps = {tag: {'op': 'video_generate'} for tag in tags}
    for number, count in [(1, 2), (3, 3), (5, 2)]:
        steps[tags[number - 1]]['inputs'] = [{'role': 'reference_image'} for _ in range(count)]
    steps['edit'] = {'op': 'compose', 'shots': [{'step': tag} for tag in tags]}
    form.update(
        media_template={'recipe': 'A speaker tries a new role.', 'workflow': {
            'root': 'edit', 'steps': steps, 'shot_steps': [[tag] for tag in tags],
        }},
        run={'action': 'render', 'job_prefix': prefix, 'copy_fit': 'ready', 'perfect_film': False,
             'template_video_spec': {'mode': 'remake', 'shot_spans': CUTS,
                                     'duration_sec': 30, 'aspect_ratio': '16:9'}},
    )
    ctx = ToolContext(session_id=session_id, user_id='u_' + uuid4().hex)
    # Light's ProductionTurn.bind_context sets these for an App render.
    set_guided_video_render(ctx, True)
    set_plugin_state(ctx, 'video.target_duration', 30)
    set_plugin_state(ctx, 'video.template_spec', form['run']['template_video_spec'])
    set_plugin_state(ctx, 'video.fixed_template', fixed_template.for_form(form))
    return ctx, form


def plan_of(ctx):
    return plugin_state(ctx, 'video.fixed_template')


def shot_request(number, count=0, **overrides):
    fields = {'action': 'submit', 'template_slot': f'cut-{number}', 'prompt': 'Follow the approved cut',
              'input_assets': [{'asset_id': f'frame-{n}', 'role': 'first_frame'} for n in range(count)]}
    return video_production.VideoGenerateArgs(**{**fields, **overrides})


@pytest.mark.parametrize('number,raw_number,raw_key,count', [
    (1, 10, 1, 2), (3, 3, 3, 3), (5, 5, 5, 2), (2, 2, 3, 0), (4, 4, 5, 0), (9, 9, 10, 0),
])
async def test_submission_binds_cut_key_and_input_roles(render, monkeypatch, number, raw_number, raw_key, count):
    ctx, _ = render
    monkeypatch.setattr('video.providers.generation.configured_target', lambda _model: (object(), object()))

    async def stop_after_binding(args, actual_ctx):
        assert actual_ctx is ctx
        assert args.shot == number
        assert args.idempotency_key == plan_of(ctx).shot_key(number)
        assert [asset.role for asset in args.input_assets] == ['reference_image'] * count
        raise video_production._RequestError('stop before paid submission')

    monkeypatch.setattr(video_production, '_resolve_open_submission', stop_after_binding)
    result = await video_production.execute_generate(shot_request(
        number, count, shot=raw_number, idempotency_key=plan_of(ctx).shot_key(raw_key),
    ), ctx)
    assert result.metadata['failure_code'] == 'video_submission_refused'
    assert result.metadata['error'] is True


@pytest.mark.parametrize('number,count', [(1, 1), (3, 2), (5, 3), (10, 0)])
async def test_trace_refusals_have_an_error_state(render, monkeypatch, number, count):
    ctx, _ = render
    submit = AsyncMock()
    monkeypatch.setattr(video_production, '_provider_submit', submit)
    result = await video_production.execute_generate(shot_request(number, count), ctx)
    assert result.metadata['error'] is True
    assert result.metadata['failure_code'] == 'invalid_template_shot'
    submit.assert_not_awaited()


async def save_job(ctx, key, *, status='completed', asset=None, session_id=None, user_id=None,
                   kind='segment', error=None):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    now = datetime.now(timezone.utc)
    job = VideoJob(id=uuid4().hex, session_id=session_id or ctx.session_id, user_id=user_id or ctx.user_id,
                   kind=kind, idempotency_key=key, status=status, output_asset_id=asset,
                   provider_task_id='provider-task', error=error, created_at=now, updated_at=now)
    async with get_db_session() as db:
        db.add(job)
    return job


async def test_wait_discovers_latest_scoped_jobs_and_ignores_a_garbled_id(render, monkeypatch):
    ctx, _ = render
    plan = plan_of(ctx)
    done = await save_job(ctx, plan.shot_key(1), asset='take-1')
    await save_job(ctx, plan.shot_key(3), status='failed')
    pending = await save_job(ctx, plan.shot_key(3, 1), asset='take-3', status='in_progress')
    await save_job(ctx, plan.shot_key(5), session_id='another-session')
    await save_job(ctx, plan.shot_key(6), user_id='another-user')
    await save_job(ctx, plan.shot_key(10))
    await save_job(ctx, plan.shot_key(2) + ':anything')
    await save_job(ctx, plan.shot_key(4), kind='compose')
    await save_job(ctx, f'light:{ctx.session_id}:8:shot2')

    async def wait(kind, ids, actual_ctx, **_):
        assert (kind, ids, actual_ctx) == ('segment', [pending.id], ctx)
        pending.status = 'completed'
        return [pending]

    monkeypatch.setattr(video_production.video_ready, 'wait_for_ready', wait)
    attach = AsyncMock(return_value=True)
    monkeypatch.setattr('video.jobs.attach_completed', attach)
    garbled = done.id[:16] + pending.id[16:]
    args = video_production.VideoGenerateArgs(action='await_ready', job_ids=[garbled])
    result = await video_production.execute_generate(args, ctx)
    assert not result.metadata.get('error')
    assert result.metadata['pending_job_ids'] == []
    assert [(job['job_id'], job['shot']) for job in result.metadata['jobs']] == [(done.id, 1), (pending.id, 3)]
    assert attach.await_count == 2


async def test_existing_take_is_reused_and_only_known_failure_gets_a_retry_key(render, monkeypatch):
    ctx, _ = render
    plan = plan_of(ctx)
    done = await save_job(ctx, plan.shot_key(2), asset='take-2')
    await save_job(ctx, plan.shot_key(4), status='failed', error='rejected input')
    monkeypatch.setattr('video.jobs.attach_completed', AsyncMock())
    monkeypatch.setattr(video_production, '_tool_job_lines', AsyncMock(return_value=['status=completed']))
    reused = await video_production.execute_generate(shot_request(2, template_retry=True), ctx)
    assert reused.metadata['job_id'] == done.id
    assert reused.metadata['reused'] is True
    retry = await video_production._fixed_shot_request(shot_request(4, template_retry=True), ctx)
    assert retry.idempotency_key == plan.shot_key(4, 1)
    result = await video_production.execute_generate(shot_request(4), ctx)
    assert result.metadata['failure_code'] == 'video_shot_failed'


async def test_failed_wait_keeps_receipts_and_ambiguous_submission_cannot_retry(render, monkeypatch):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    ctx, _ = render
    plan = plan_of(ctx)
    job = await save_job(ctx, plan.shot_key(1), status='failed', error='Submission outcome may be ambiguous; reconcile before retrying')
    async with get_db_session() as db:
        row = await db.get(VideoJob, job.id)
        row.provider_task_id = None
    monkeypatch.setattr(video_production.video_ready, 'acknowledge_failure', AsyncMock())
    result = await video_production.execute_generate(video_production.VideoGenerateArgs(action='await_ready'), ctx)
    assert result.metadata['failure_code'] == 'video_shot_failed'
    assert result.metadata['jobs'][0]['shot'] == 1
    submit = AsyncMock()
    monkeypatch.setattr(video_production, '_provider_submit', submit)
    retry = await video_production.execute_generate(shot_request(1, 2, template_retry=True), ctx)
    assert retry.metadata['error'] is True
    assert 'Reconcile' in retry.output
    submit.assert_not_awaited()


async def test_perfect_film_retake_preserves_the_slot_after_review(render, monkeypatch):
    ctx, form = render
    form['run']['perfect_film'] = True
    plan = fixed_template.for_form(form)
    set_plugin_state(ctx, 'video.fixed_template', plan)
    done = await save_job(ctx, plan.shot_key(2), asset='take-2')
    review_states = AsyncMock(return_value={done.id: 'ready'})
    monkeypatch.setattr('video.shot_review.states', review_states)
    retry = await video_production._fixed_shot_request(shot_request(2, template_retry=True), ctx)
    assert retry.idempotency_key == plan.shot_key(2, 1)
    review_states.assert_awaited_once_with(ctx, [done.id])


async def test_background_recovery_reenters_the_fixed_slot_workflow(render):
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.session import Session
    from db.models.video_job import VideoJob
    from sqlalchemy import select
    from video.job_recovery import _accept_idle_completion

    ctx, form = render
    job = await save_job(ctx, plan_of(ctx).shot_key(2), asset='take-2')
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, user_id=ctx.user_id, workspace_id='workspace', project_id='project',
                       agent='build', status='idle', light_entry='video', light_production=form,
                       created_at=now, updated_at=now))
        row = await db.get(VideoJob, job.id)
        row.result_data = {'completion_delivery_pending': True}
    await _accept_idle_completion(job, {
        'delivery': 'followup', 'prompt': 'Manually list job_ids for waiting',
        'system': True, 'origin_ref': {}, 'client_id': f'vjob:{job.id}',
    })
    async with get_db_session() as db:
        wake = await db.scalar(select(AgentInboxItem).where(AgentInboxItem.session_id == ctx.session_id))
    assert 'video_generate(action="await_ready")' in wake.prompt
    assert 'job_ids' not in wake.prompt
    assert wake.origin_ref['job_prefix'] == plan_of(ctx).prefix
    assert wake.origin_ref['entrypoint'] == 'light_video_resume'


async def test_export_uses_nine_original_cuts_and_waits_for_its_own_job(render, monkeypatch):
    from video.timeline import AudioClip

    ctx, _ = render
    plan = plan_of(ctx)
    for number in range(9, 0, -1):
        await save_job(ctx, plan.shot_key(number), asset=f'take-{number}')
    shots = [{'asset': f'take-{number}', 'duration_sec': 1.4} for number in range(9, 0, -1)]
    shots.insert(0, {'asset': 'extra-clip', 'duration_sec': 1.4})
    shots[1].update(in_sec=0.3, speed=1.1)
    host = 'fixture.oss-cn-shanghai.aliyuncs.com'
    monkeypatch.setattr(video_compose, '_oss_or_refuse', lambda: SimpleNamespace(host=host))

    async def resolve(timeline, *_):
        assert [shot.asset for shot in timeline.shots] == [f'take-{n}' for n in range(1, 10)]
        return timeline.model_copy(update={
            'shots': [shot.model_copy(update={'asset': f'https://{host}/{shot.asset}.mp4'}) for shot in timeline.shots],
        })

    monkeypatch.setattr(video_compose, '_resolve_shot_assets', resolve)
    monkeypatch.setattr('video.netease_music.prepared', lambda *_: SimpleNamespace(credit=lambda: {}, sec=45))
    monkeypatch.setattr('video.music_catalog.music_audio', lambda *_a, **_k: AudioClip(
        library_id='icepublic-fixture', source_sec=45, to_sec=30,
    ))
    monkeypatch.setattr('video.music_catalog.snap_cuts', lambda *_: pytest.fail('Music cannot move fixed cuts'))

    compile_ims = video_compose._compile

    def compile_timeline(timeline, **kwargs):
        assert timeline.shot_spans() == CUTS
        assert timeline.shots[8].in_sec == 0.3
        assert (timeline.canvas.width, timeline.canvas.height) == (1280, 720)
        compiled = compile_ims(timeline, **kwargs)
        assert len(compiled.timeline['VideoTracks'][0]['VideoTrackClips']) == 9
        return compiled

    monkeypatch.setattr(video_compose, '_compile', compile_timeline)
    result = await video_compose.execute_compose(video_compose.VideoComposeArgs(
        action='validate', template_stage='final', idempotency_key='wrong-export-key', music={
            'track_id': 'netease:1', 'cut_after': [1, 2],
        }, timeline={'shots': shots, 'canvas': {'width': 720, 'height': 1280}},
    ), ctx)
    assert result.metadata['valid'] is True, result.output
    assert result.metadata['duration_sec'] == 30

    export = await save_job(ctx, plan.compose_key('final'), kind='compose')
    wait = AsyncMock(return_value=[export])
    monkeypatch.setattr(video_compose.video_ready, 'wait_for_ready', wait)
    monkeypatch.setattr(video_compose, '_status_result', AsyncMock(return_value=ToolResult()))
    await video_compose.execute_compose(video_compose.VideoComposeArgs(
        action='await_ready', template_stage='final', job_id='garbled-id',
    ), ctx)
    wait.assert_awaited_once_with('compose', [export.id], ctx, wait_seconds=None)


async def test_partial_replacement_preserves_the_other_original_cuts(render):
    ctx, form = render
    spec = form['run']['template_video_spec']
    spec.update(mode='replace', replacement_shots=[3], original_asset_id='original-source')
    plan = fixed_template.for_form(form)
    set_plugin_state(ctx, 'video.fixed_template', plan)
    await save_job(ctx, plan.shot_key(3), asset='new-take')
    timeline = await video_compose._fixed_template_timeline({}, ctx)
    assert timeline.shot_spans() == CUTS
    assert timeline.shots[2].asset == 'new-take'
    assert [(shot.asset, shot.in_sec, shot.volume) for i, shot in enumerate(timeline.shots) if i != 2] == [
        ('original-source', start, 1) for i, (start, _) in enumerate(CUTS) if i != 2
    ]


async def test_export_refusal_reports_missing_slots(render, monkeypatch):
    ctx, _ = render
    monkeypatch.setattr(video_compose, '_oss_or_refuse', lambda: SimpleNamespace(host='oss.example'))
    result = await video_compose.execute_compose(video_compose.VideoComposeArgs(
        action='validate', template_stage='final',
    ), ctx)
    assert result.metadata['error'] is True
    assert result.metadata['failure_code'] == 'composition_validation_failed'
    assert 'cut-9' in result.output


@pytest.mark.parametrize('error,code', [(httpx.ReadTimeout, 'music_upstream_timeout'),
                                       (httpx.ConnectError, 'music_upstream_failed')])
async def test_music_search_reports_upstream_failure(render, monkeypatch, error, code):
    ctx, _ = render
    monkeypatch.setattr(music_search.netease_music, 'api_base', lambda: 'https://music.example')
    monkeypatch.setattr(music_search.netease_music, 'search', AsyncMock(side_effect=error('upstream error')))
    result = await music_search.search(music_search.MusicSearchArgs(query='cinematic'), ctx)
    assert result.metadata == {'error': True, 'failure_code': code}
    assert 'fallback' in result.output


async def test_fixed_template_replaces_single_clip_guidance(render):
    from agent.extensions import project_history
    from agent.loop import _to_llm_messages
    from models.message import MessageWithParts, ToolPartData, ToolStatus

    ctx, form = render
    session = SimpleNamespace(light_entry='video', light_production=form)
    instruction = production_form.turn_instruction(session, 'render')
    assert '<skill_content name="fixed-template-video">' in instruction
    assert '"slot": "cut-9"' in instruction
    available = {tool: SimpleNamespace(id=tool) for tool in ['skill', 'video_generate', 'video_compose']}
    assert production_form.restrict_guided_tools(available, session, 'render').keys() == {'video_generate', 'video_compose'}
    assert plan_of(ctx).minimum_take_duration(7) == 6

    part = ToolPartData(id='part_skill', tool='skill', call_id='call_skill', status=ToolStatus.COMPLETED,
                        input={'skill': 'light-video'}, output='Make a single 15-second clip')
    history = [MessageWithParts(id='msg_video', session_id=ctx.session_id, role='assistant', parts=[part])]
    ordinary = _to_llm_messages(await project_history(history, ctx=ToolContext(session_id=ctx.session_id)))
    fixed = _to_llm_messages(await project_history(history, ctx=ctx))
    assert ordinary[-1]['content'] == 'Make a single 15-second clip'
    assert 'Use the current fixed-template skill' in fixed[-1]['content']
    assert fixed[-1]['tool_call_id'] == ordinary[-1]['tool_call_id']
    assert history[0].parts[0].output == 'Make a single 15-second clip'


def test_fixed_template_retry_replays_refused_shots_under_their_slot_keys(render):
    _, form = render
    form["run"] = {**form["run"], "retry_rejected_jobs": ["video_1"]}
    instruction = production_form.turn_instruction(SimpleNamespace(light_entry='video', light_production=form), 'render')
    assert 'video_generate(action=retry_rejected' in instruction and '["video_1"]' in instruction


async def test_retry_rejected_is_not_bound_to_a_template_slot(render):
    ctx, _ = render
    result = await video_production.execute_generate(
        video_production.VideoGenerateArgs(action='retry_rejected', job_id='video_unknown'), ctx)
    # No slot error: the replay keeps the refused job's own key, and an unlisted job is refused.
    assert result.title == 'Video retry unavailable'


def test_a_failed_shot_batch_replays_its_full_receipt():
    from agent.loop import _to_llm_messages
    from agent.tools.result_metadata import persisted_tool_metadata
    from models.message import MessageWithParts, ToolPartData, ToolStatus

    receipt = 'Shot 3 failed: the provider refused the reference. Shots 1-2 are ready; retry shot 3 only. ' * 4
    metadata = persisted_tool_metadata({'error': True, 'failure_code': 'video_shot_failed', 'preserve_output': True})
    assert metadata['preserve_output'] is True

    def replay(metadata):
        part = ToolPartData(id='part_shots', tool='video_generate', call_id='call_shots', status=ToolStatus.ERROR,
                            input={}, output=receipt, error=receipt, metadata=metadata)
        return _to_llm_messages([MessageWithParts(id='msg', session_id='s', role='assistant', parts=[part])])[-1]['content']

    assert replay(metadata) == receipt
    assert replay({'error': True}).startswith('[Error]') and len(replay({'error': True})) < len(receipt)
