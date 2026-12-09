"""RunningHub Turbo contract: separate endpoints, protected references and polling."""
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from core.config import OpenBoxConfig
from video.tools import production as vp
from video.providers import router as providers
from video.providers.runninghub import FrameValidationError, MODEL, PREFIX, prepare_frame_assets


@pytest.fixture
def config(monkeypatch):
    cfg = OpenBoxConfig.model_validate({
        'provider': {'runninghub': {'api_key': 'test-only', 'base_url': 'https://video.invalid'}},
        'video_generation': {
            'model': MODEL, 'default_resolution': '768p', 'default_duration': 5,
            'models': [{
                'id': MODEL, 'channel': 'runninghub', 'provider': 'runninghub',
                'resolutions': ['480p', '768p'], 'duration_range': [5, 15],
                'supports_smart_duration': False, 'supports_first_last_frame': True,
                'supports_reference_video': False, 'supports_reference_audio': False,
            }],
        },
    })
    monkeypatch.setattr('core.config.get_config', lambda: cfg)
    return cfg


@pytest.fixture
def route(config):
    return providers.resolve_route(MODEL, config)


def payload(route, **overrides):
    args = dict(prompt='小狗玩球', refs=[], resolution='768p', ratio='16:9',
                duration=5, generate_audio=True, watermark=False)
    args.update(overrides)
    return providers.build_payload(route, **args)


def test_route_has_dedicated_protocol_and_bearer_auth(route):
    assert route.channel == 'runninghub' and route.wire_format == 'runninghub_v2'
    assert providers.auth_header(route) == 'Bearer test-only'


def test_text_payload_matches_official_contract(route):
    path, body = payload(route)
    assert path == PREFIX + '/text-to-video'
    assert body == {'prompt': '小狗玩球', 'resolution': '768p', 'duration': '5', 'aspectRatio': '16:9'}


@pytest.mark.parametrize('roles', [('first_frame',), ('last_frame', 'first_frame')])
def test_image_payload_routes_frames_without_text_aspect_ratio(route, roles):
    refs = [{'kind': 'image', 'role': role, 'url': f'https://asset.invalid/{role}.png'} for role in roles]
    path, body = payload(route, refs=refs, ratio='adaptive')
    assert path == PREFIX + '/image-to-video'
    assert body['firstFrameUrl'] == refs[-1]['url']
    assert body['duration'] == '5' and body['resolution'] == '768p'
    assert 'aspectRatio' not in body and 'ratio' not in body and 'model' not in body
    assert ('lastFrameUrl' in body) == (len(roles) == 2)
    if len(roles) == 2:
        assert body['lastFrameUrl'] == refs[0]['url']


@pytest.mark.parametrize('changes', [
    {'duration': 4}, {'duration': 16}, {'duration': -1}, {'resolution': '720p'},
    {'prompt': 'a' * 2049}, {'prompt': ''}, {'watermark': True}, {'generate_audio': False},
    {'ratio': 'adaptive'},
    {'refs': [{'kind': 'video', 'url': 'https://a.invalid/x.mp4'}]},
    {'refs': [{'kind': 'audio', 'url': 'https://a.invalid/x.mp3'}]},
    {'refs': [{'kind': 'image', 'role': 'last_frame', 'url': 'https://a.invalid/x.png'}], 'ratio': 'adaptive'},
    {'refs': [{'kind': 'image', 'role': 'reference_image', 'url': 'https://a.invalid/x.png'}], 'ratio': 'adaptive'},
    {'refs': [{'kind': 'image', 'url': 'https://a.invalid/x.png'}], 'ratio': 'adaptive'},
    {'refs': [{'kind': 'image', 'url': 'https://a.invalid/x.png'}] * 2, 'ratio': 'adaptive'},
    {'refs': [{'kind': 'image', 'url': 'https://a.invalid/x.png'}] * 3, 'ratio': 'adaptive'},
    {'refs': [{'kind': 'image', 'url': 'https://a.invalid/x.png'}], 'ratio': '16:9'},
])
def test_unsupported_inputs_fail_before_paid_submit(route, changes):
    with pytest.raises(providers.VideoRequestError):
        payload(route, **changes)


def image_bytes(image_format: str) -> bytes:
    output = BytesIO()
    Image.new('RGB', (16, 16), 'red').save(output, format=image_format)
    return output.getvalue()


async def test_gif_is_converted_to_a_jpeg_for_runninghub(monkeypatch):
    asset = SimpleNamespace(id='frame', oss_key='source.gif')
    oss = SimpleNamespace(get_object=AsyncMock(return_value=image_bytes('GIF')), put_object=AsyncMock())
    monkeypatch.setattr('core.oss.get_oss', lambda: oss)

    copies = await prepare_frame_assets([asset], ['first_frame'], user_id='u', save_copies=True)

    stored_key, stored_bytes = oss.put_object.await_args.args
    assert copies == {asset.id: stored_key}
    assert stored_key.endswith('.jpg') and stored_key != asset.oss_key
    assert oss.put_object.await_args.kwargs == {'content_type': 'image/jpeg', 'forbid_overwrite': True}
    with Image.open(BytesIO(stored_bytes)) as image:
        assert image.format == 'JPEG'


@pytest.mark.parametrize('source', [b'<svg xmlns="http://www.w3.org/2000/svg"/>', b'damaged frame'])
async def test_undecodable_frame_fails_before_upload(monkeypatch, source):
    asset = SimpleNamespace(id='frame', oss_key='source')
    oss = SimpleNamespace(get_object=AsyncMock(return_value=source), put_object=AsyncMock())
    monkeypatch.setattr('core.oss.get_oss', lambda: oss)

    with pytest.raises(FrameValidationError, match='首帧'):
        await prepare_frame_assets([asset], ['first_frame'], user_id='u', save_copies=True)

    oss.put_object.assert_not_awaited()


# From the production base c1185d18 (4bb0d546:docs/kernel-refactor/production-alignment.md).
def _frame(size):
    data = BytesIO()
    Image.new('RGB', size).save(data, format='PNG')
    return data.getvalue()


@pytest.mark.parametrize('mime', ['video/mp4', 'audio/mpeg'])
def test_other_media_cannot_be_used_as_frames(route, mime):
    with pytest.raises(providers.VideoRequestError, match='needs an image'):
        providers.validate_request(route, resolution='768p', ratio='adaptive', duration=5,
                                   generate_audio=True, input_mimes=[mime])


@pytest.mark.parametrize('action,role,source_size', [
    ('validate', 'first_frame', (1536, 608)),
    ('validate', 'last_frame', (100, 251)),
    ('submit', 'first_frame', (1536, 608)),
    ('submit', 'last_frame', (100, 251)),
])
async def test_wide_and_tall_frames_are_prepared_without_restricting_user_images(config, route, monkeypatch, action, role, source_size):
    from unittest.mock import Mock
    from tool.framework.tool import ToolContext

    data = {key: _frame(source_size if key == role else (100, 250)) for key in ('first_frame', 'last_frame')}
    async def owned(asset_id, _ctx):
        return SimpleNamespace(id=asset_id, mime='image/png', oss_key=asset_id, size=len(data[asset_id]))

    monkeypatch.setattr('video.jobs.find_owned_asset', owned)
    monkeypatch.setattr(vp, '_session_video_model_id', AsyncMock(return_value=None))
    monkeypatch.setattr(vp, '_session_video_resolution', AsyncMock(return_value=None))
    monkeypatch.setattr(vp, '_daily_submit_count', AsyncMock(return_value=0))
    monkeypatch.setattr('video.providers.generation.configured_target', lambda _model: (route, config.video_generation))
    monkeypatch.setattr(vp, '_check_submit_budget', AsyncMock())
    monkeypatch.setattr(vp, '_run_rejected_submission', AsyncMock(return_value=None))
    monkeypatch.setattr('billing.media.precheck_compose', AsyncMock())
    monkeypatch.setattr('billing.partner.quote_generation_for_session',
                        AsyncMock(return_value=SimpleNamespace(credits=1, snapshot={})))
    reserve = Mock()
    monkeypatch.setattr('autopilot.ledger.guard_paid_step', reserve)
    copy = AsyncMock()
    oss = SimpleNamespace(get_object=AsyncMock(side_effect=lambda key, **_: data[key]), put_object=copy)
    monkeypatch.setattr('core.oss.get_oss', lambda: oss)
    refs = Mock(side_effect=vp._RequestError('stop after preparing the provider inputs'))
    monkeypatch.setattr(vp, '_presigned_provider_refs', refs)
    submit = AsyncMock()
    monkeypatch.setattr(providers, 'submit', submit)
    args = vp.VideoGenerateArgs(action=action, idempotency_key='frame-preflight', prompt='按指定首尾帧生成', ratio='adaptive', input_assets=[
        {'asset_id': key, 'role': key} for key in data
    ])

    result = await vp.execute_generate(args, ToolContext(user_id='u', session_id='s'))
    if action == 'validate':
        assert result.metadata['valid'] is True, result.output
        copy.assert_not_awaited()
        reserve.assert_not_called()
    else:
        assert 'stop after preparing' in result.output
        copy.assert_awaited_once()
        key, adapted = copy.await_args.args
        assert key.startswith(f'analysis/u/runninghub-frames/{role}-')
        assert refs.call_args.kwargs['provider_image_keys'] == {role: key}
        with Image.open(BytesIO(adapted)) as frame:
            assert 0.4 <= frame.width / frame.height <= 2.5
            assert frame.width >= source_size[0] and frame.height >= source_size[1]
        reserve.assert_called_once()
    submit.assert_not_awaited()


def test_preparation_compresses_large_files_and_preserves_edges(monkeypatch):
    from video.providers import runninghub as video_runninghub

    image = Image.new('RGB', (150, 50), 'white')
    image.paste('green', (0, 0, 16, 50))
    image.paste('red', (134, 0, 150, 50))
    source = BytesIO()
    image.save(source, format='PNG')
    original = source.getvalue() + b'0' * 2000
    monkeypatch.setattr(video_runninghub, 'MAX_FRAME_BYTES', 1500)
    derived = video_runninghub._adapt_frame(original)
    assert len(derived) <= 1500
    with Image.open(BytesIO(derived)) as frame:
        assert frame.size == (150, 60)
        assert frame.getpixel((4, 30))[1] > 80
        assert frame.getpixel((145, 30))[0] > 200


@pytest.mark.parametrize('images,ratio', [(False, '9:16'), (True, 'adaptive')])
async def test_default_selection_and_image_ratio_follow_conversation_inputs(config, monkeypatch, images, ratio):
    monkeypatch.setattr(vp, '_session_video_model_id', AsyncMock(return_value=None))
    monkeypatch.setattr(vp, '_session_video_resolution', AsyncMock(return_value=None))
    args = vp.VideoGenerateArgs(action='validate', prompt='小狗玩球',
                                input_assets=[{'asset_id': 'image-one'}] if images else [])
    approved = await vp._resolve_open_submission(args, object())
    assert approved['ratio'] == ratio and approved['resolution'] == '768p'
    assert approved['duration'] == 5
    # A real explicit ratio is not silently discarded for image generation.
    approved = await vp._resolve_open_submission(args.model_copy(update={'ratio': '1:1'}), object())
    assert approved['ratio'] == '1:1'


def mock_http(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))


async def test_submit_and_query_use_different_post_paths_and_string_id(route, monkeypatch):
    task_id = '2102958721100820482'
    calls = []
    def handler(request):
        calls.append(request)
        assert request.method == 'POST' and request.headers['Authorization'] == 'Bearer test-only'
        body = json.loads(request.content)
        if request.url.path == PREFIX + '/text-to-video':
            assert body['duration'] == '5'
            return httpx.Response(200, json={'taskId': task_id, 'status': 'QUEUED', 'errorCode': ''})
        assert request.url.path == '/openapi/v2/query' and body == {'taskId': task_id}
        return httpx.Response(200, json={'taskId': task_id, 'status': 'SUCCESS', 'errorCode': '',
                             'results': [{'outputType': 'mp4', 'url': 'https://asset.invalid/out.mp4'}]})
    mock_http(monkeypatch, handler)
    path, body = payload(route)
    accepted = await providers.submit(route, path, body)
    assert providers.extract_task_id(route, accepted) == task_id
    done = await providers.status(route, task_id)
    assert providers.normalize_state(route, done) == 'completed'
    assert providers.result_video_url(route, done) == 'https://asset.invalid/out.mp4'
    assert len(calls) == 2


async def test_http_200_business_error_is_a_safe_rejection_without_secret_echo(route, monkeypatch):
    mock_http(monkeypatch, lambda _: httpx.Response(200, json={
        'taskId': None, 'errorCode': '605', 'errorMessage': 'SECRET provider internals',
    }))
    with pytest.raises(providers.VideoRequestError) as exc:
        await providers.submit(route, *payload(route))
    detail = providers.submission_rejection(exc.value)
    assert detail['code'] == 'runninghub_605' and detail['submission_outcome'] == 'rejected'
    assert detail['retryable'] is False and 'SECRET' not in str(detail)


async def test_error_with_accepted_task_is_kept_for_recovery(route, monkeypatch):
    mock_http(monkeypatch, lambda _: httpx.Response(200, json={
        'taskId': '2102958721100820482', 'status': 'QUEUED', 'errorCode': '999',
    }))
    data = await providers.submit(route, *payload(route))
    assert providers.extract_task_id(route, data) == '2102958721100820482'
    assert providers.normalize_state(route, data) == 'queued'


async def test_query_auth_error_is_not_terminal_task_failure(route, monkeypatch):
    mock_http(monkeypatch, lambda _: httpx.Response(200, json={'errorCode': '401', 'errorMessage': 'SECRET'}))
    with pytest.raises(providers.VideoRequestError) as exc:
        await providers.status(route, 'task-one')
    assert 'SECRET' not in str(exc.value)


@pytest.mark.parametrize("state,reason,retryable", [
    ("FAILED", "Failed to download input media. https://example.com/?Signature=SECRET", True),
    ("FAILED", "输入素材下载失败，请确认链接可公网访问后重试", True),
    ("FAILED", "First-frame aspect ratio invalid", False),
    ("RUNNING", "Failed to download input media", False),
])
def test_runninghub_preserves_a_safe_retry_reason_only_for_terminal_input_download_failures(
    route, state, reason, retryable,
):
    from video.providers.runninghub import INPUT_DOWNLOAD_FAILED

    data = {"taskId": "task-one", "status": state, "errorCode": "1007", "errorMessage": reason}
    failure = vp._provider_failure(route, data, "failed", {"usage": {"units": 1}})
    assert "SECRET" not in failure["error"]
    if retryable:
        assert failure["result_data"] == {"usage": {"units": 1}, "failure_code": INPUT_DOWNLOAD_FAILED}
        assert "下载" in failure["error"]
    else:
        assert "result_data" not in failure


@pytest.mark.parametrize('data,expected', [
    ({'status': 'QUEUED'}, 'queued'), ({'status': 'RUNNING'}, 'in_progress'),
    ({'status': 'FAILED', 'errorCode': '605'}, 'failed'), ({'status': 'CANCELLED'}, 'cancelled'),
    ({'status': 'SUCCESS', 'results': None}, 'in_progress'),
    ({'status': 'SUCCESS', 'results': [{'outputType': 'png', 'url': 'https://a.invalid/x.png'}]}, 'in_progress'),
])
def test_status_contract_never_finishes_without_a_video(route, data, expected):
    assert providers.normalize_state(route, data) == expected


@pytest.mark.parametrize('roles,valid', [
    ([None], False), (['reference_image'], False),
    (['reference_image', 'reference_image'], False),
    (['first_frame', 'last_frame', 'reference_image'], False),
    (['first_frame'], True), (['last_frame', 'first_frame'], True),
])
async def test_validate_checks_explicit_intent_and_reports_asset_bindings(config, route, monkeypatch, roles, valid):
    from tool.framework.tool import ToolContext
    # Actual asset IDs are resolved before routing; list order does not decide
    # which of the pictures becomes the start or end of the shot.
    rows = {
        f'asset-{i}': SimpleNamespace(id=f'asset-{i}', mime='image/png', oss_key=f'frame-{i}.png')
        for i in range(len(roles))
    }
    async def owned(asset_id, _ctx):
        return rows[asset_id]
    oss = SimpleNamespace(get_object=AsyncMock(return_value=image_bytes('PNG')), put_object=AsyncMock())
    monkeypatch.setattr('core.oss.get_oss', lambda: oss)
    monkeypatch.setattr('video.jobs.find_owned_asset', owned)
    monkeypatch.setattr(vp, '_session_video_model_id', AsyncMock(return_value=None))
    monkeypatch.setattr(vp, '_session_video_resolution', AsyncMock(return_value=None))
    monkeypatch.setattr(vp, '_daily_submit_count', AsyncMock(return_value=0))
    monkeypatch.setattr('video.providers.generation.configured_target', lambda _model: (route, config.video_generation))
    submit = AsyncMock(side_effect=AssertionError('an estimate must never pay'))
    monkeypatch.setattr(providers, 'submit', submit)
    args = vp.VideoGenerateArgs(action='validate', prompt='按指定素材生成', input_assets=[
        {'asset_id': f'asset-{i}', 'role': role} for i, role in enumerate(roles)
    ])
    result = await vp.execute_generate(args, ToolContext(user_id='u', session_id='s'))
    assert result.metadata['valid'] is valid, result.output
    if valid:
        assert result.metadata['input_bindings'] == [
            {'asset_id': f'asset-{i}', 'role': role} for i, role in enumerate(roles)
        ]
        assert 'operation=image-to-video' in result.output
        # e 2026-11-03: naming the product beside its own first frame made the model draw another mouse.
        assert 'subject_note=' in result.output and '参考图片1的鼠标' in result.output
        assert 'estimated_credits' not in result.metadata and 'credits' not in result.output
    else:
        assert 'estimated_credits' not in result.metadata
    assert oss.get_object.await_count == (len(roles) if valid else 0)
    oss.put_object.assert_not_awaited()
    submit.assert_not_awaited()


async def test_reusing_an_asset_as_both_endpoints_does_not_silently_drop_its_last_frame(monkeypatch):
    row = SimpleNamespace(id='loop-frame', mime='image/png')
    monkeypatch.setattr('video.jobs.find_owned_asset', AsyncMock(return_value=row))
    refs = [vp.VideoInputRef(asset_id=row.id, role=role) for role in ['first_frame', 'last_frame', 'first_frame']]
    rows, roles = await vp._resolve_open_inputs(refs, object())
    assert [r.id for r in rows] == [row.id, row.id]
    assert roles == ['first_frame', 'last_frame']
