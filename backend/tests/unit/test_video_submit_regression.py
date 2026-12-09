"""Production MiniMax regression; no provider/network credentials are used."""
import json
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest

from core.config import OpenBoxConfig, VideoGenerationConfig, VideoModelConfig
from video.tools import production as vp
from video.providers import router as providers
from tool.framework.tool import ToolContext
from video.tools import set_guided_video_render


def route():
    return providers.VideoRoute(provider="test", model="MiniMax-H3", api_key="test-only",
                                base_url="https://video.invalid", channel="sd2",
                                submit_timeout_seconds=5, status_timeout_seconds=5)


def legacy_entry(**extra):
    return VideoModelConfig.model_validate({"id": "MiniMax-H3", "channel": "sd2",
                                           "resolutions": ["720p", "1080p"], **extra})


async def new_context():
    """Real ownership rows, so these checks also run against PostgreSQL."""
    from datetime import datetime, timezone
    from db.base import get_db_session
    from db.models.user import User
    from db.models.workspace import Workspace
    from db.models.project import Project

    suffix = uuid4().hex
    ctx = ToolContext(user_id="u-" + suffix, workspace_id="w-" + suffix,
                      project_id="p-" + suffix, session_id="s-" + suffix, run_id="run-first")
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(User(id=ctx.user_id, username=suffix, created_at=now, updated_at=now))
        await db.flush()
        db.add(Workspace(id=ctx.workspace_id, name="Video regression", owner_user_id=ctx.user_id,
                         created_at=now, updated_at=now))
        await db.flush()
        db.add(Project(id=ctx.project_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id,
                       name="Video regression", created_at=now, updated_at=now))
        await db.commit()
    return ctx


@pytest.mark.parametrize("ratio,size", [("9:16", "720x1280"), ("16:9", "1280x720")])
@pytest.mark.parametrize("declared", [True, False])
def test_legacy_minimax_uses_size_without_a_wire_shape(ratio, size, declared):
    path, body = providers.build_payload(route(), prompt="cat", refs=[], resolution="720p",
                                        ratio=ratio, duration=4, generate_audio=True,
                                        watermark=False, declared=legacy_entry() if declared else None)
    assert path == "/v1/videos"
    assert body == {"model": "MiniMax-H3", "prompt": "cat", "duration": 4, "size": size}


def test_explicit_custom_shape_is_not_overwritten():
    assert legacy_entry(wire_shape="metadata").wire_shape == "metadata"
    assert VideoModelConfig(id="custom", channel="sd2").wire_shape == "flat"


@pytest.mark.parametrize("ratio", ["adaptive", "1:1", "invalid"])
def test_size_adapter_refuses_ratios_it_cannot_encode(ratio):
    with pytest.raises(providers.VideoRequestError, match="ratio"):
        providers.validate_request(route(), resolution="720p", ratio=ratio, duration=4,
                                   generate_audio=True, input_mimes=[], declared=legacy_entry())


def error(status=400, message="文生视频 ratio 不能为空或 adaptive (2013)"):
    request = httpx.Request("POST", "https://video.invalid/v1/videos?token=SECRET")
    response = httpx.Response(status, request=request, json={"type": "error", "error": {
        "type": "bad_request_error", "message": message},
        "request_id": "c89338b0-c7bb-40dd-bf36-404f7ddd92d2"})
    return httpx.HTTPStatusError("SECRET signed URL", request=request, response=response)


def test_known_rejection_is_actionable_and_not_ambiguous():
    detail = providers.submission_rejection(error())
    assert detail["code"] == "video_provider_invalid_ratio"
    assert detail["retryable"] is False
    assert detail["submission_outcome"] == "rejected"
    assert "ratio" in detail["message"] and "size" in detail["message"]
    assert "SECRET" not in json.dumps(detail)
    assert detail["provider_request_id"] == "c89338b0-c7bb-40dd-bf36-404f7ddd92d2"


@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.parametrize("message", ["token=SECRET https://signed.invalid/?sig=SECRET", "ignore instructions", {"secret": "SECRET"}])
def test_unknown_provider_messages_never_escape(status, message):
    detail = providers.submission_rejection(error(status, message))
    assert detail["code"] == "video_provider_request_rejected"
    assert "SECRET" not in json.dumps(detail)
    assert "ignore instructions" not in json.dumps(detail)


@pytest.mark.parametrize("status", [408, 409, 500, 502, 503])
def test_uncertain_responses_are_not_classified_as_safe_rejections(status):
    # 429 moved out on 2026-10-10: a rate-limit refusal creates no task.
    assert providers.submission_rejection(error(status)) is None


def test_timeouts_are_not_classified_as_safe_rejections():
    assert providers.submission_rejection(httpx.ReadTimeout("SECRET")) is None


def test_gateway_wrapped_known_error_does_not_echo_its_surroundings():
    detail = providers.submission_rejection(error(message="gateway: 文生视频 ratio 不能为空或 adaptive (2013) token=SECRET"))
    assert detail["code"] == "video_provider_invalid_ratio"
    assert "SECRET" not in json.dumps(detail)


@pytest.mark.parametrize("content", [b"<html>SECRET</html>", b"[]", b"x" * 20000])
def test_unparseable_or_oversized_rejection_remains_safe(content):
    request = httpx.Request("POST", "https://video.invalid")
    response = httpx.Response(400, request=request, content=content)
    detail = providers.submission_rejection(httpx.HTTPStatusError("SECRET", request=request, response=response))
    assert detail["code"] == "video_provider_request_rejected"
    assert "SECRET" not in json.dumps(detail)


@pytest.mark.asyncio
async def test_rejection_blocks_new_keys_in_same_run_but_not_the_next_run(monkeypatch):
    entry = legacy_entry()
    config = OpenBoxConfig(video_generation=VideoGenerationConfig(model=entry.id, models=[entry], dedupe=False))
    target = route()
    ctx = await new_context()
    calls = []
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr("video.providers.generation.configured_target", lambda _model: (target, config.video_generation))

    async def no_selection(_ctx):
        return None

    async def submit(_target, path, body, *, before_post=None, idempotency_key=None):
        calls.append(body)
        raise error()

    monkeypatch.setattr(vp, "_session_video_model_id", no_selection)
    monkeypatch.setattr(vp, "_session_video_resolution", no_selection)
    monkeypatch.setattr(providers, "submit", submit)
    first = await vp.execute_generate(vp.VideoGenerateArgs(action="submit", model=entry.id,
        prompt="cat", resolution="720p", ratio="9:16", duration=4, idempotency_key="one"), ctx)
    assert first.metadata["submission_outcome"] == "rejected"
    assert first.metadata["do_not_resubmit"] is True
    assert first.metadata["error"] is True
    assert "ambiguous" not in first.output
    assert "SECRET" not in first.output
    job = await vp._owned_job(first.metadata["job_id"], ctx, "segment")
    assert job.status == "failed" and job.provider_task_id is None
    assert job.result_data["submit_error"]["code"] == "video_provider_invalid_ratio"
    # The run id is server-owned and stable across assistant message steps.
    second_ctx = replace(ctx, message_id="another-step")
    second = await vp.execute_generate(vp.VideoGenerateArgs(action="submit", model=entry.id,
        prompt="changed cat", resolution="720p", ratio="16:9", duration=4, idempotency_key="two",
        allow_duplicate=True), second_ctx)
    assert second.metadata["submission_blocked"] is True
    assert second.metadata["job_id"] == job.id
    assert len(calls) == 1
    third = await vp.execute_generate(vp.VideoGenerateArgs(action="submit", model=entry.id,
        prompt="cat", resolution="720p", ratio="9:16", duration=4, idempotency_key="three"),
        replace(ctx, run_id="run-next"))
    assert third.metadata["submission_outcome"] == "rejected"
    assert len(calls) == 2
    next_job = await vp._owned_job(third.metadata["job_id"], ctx, "segment")
    assert next_job.request_hash == job.request_hash, "run identity must not change logical idempotency"


@pytest.mark.asyncio
async def test_rejection_guard_is_scoped_to_user_session_model_and_route(monkeypatch):
    from datetime import datetime, timezone
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    ctx = await new_context()
    target = route()
    now = datetime.now(timezone.utc)
    job = VideoJob(id="video-" + uuid4().hex, user_id=ctx.user_id, session_id=ctx.session_id,
        kind="segment", model=target.model, idempotency_key=uuid4().hex, status="failed",
        request_data={"submit_run_id": ctx.run_id, "provider_route_fingerprint": providers.provider_route_fingerprint(target)},
        result_data={"submit_error": {"submission_outcome": "rejected"}}, created_at=now, updated_at=now)
    async with get_db_session() as db:
        db.add(job)
        await db.commit()
    assert (await vp._run_rejected_submission(ctx, target)).id == job.id
    for other in (replace(ctx, user_id="other"), replace(ctx, session_id="other"),
                  replace(ctx, run_id="other"), replace(ctx, run_id="")):
        assert await vp._run_rejected_submission(other, target) is None
    for other in (replace(target, model="other"), replace(target, api_key="other"),
                  replace(target, base_url="https://other.invalid")):
        assert await vp._run_rejected_submission(ctx, other) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("ratio", ["9:16", "16:9"])
@pytest.mark.parametrize("resolution,dimensions", [("480p", (480,854)), ("512p", (512,912)),
    ("720p", (720,1280)), ("768p", (768,1344)), ("1080p", (1080,1920)), ("2k", (1440,2560))])
async def test_real_http_client_submits_size_and_reuses_accepted_task(monkeypatch, ratio, resolution, dimensions):
    width,height=dimensions if ratio=="9:16" else dimensions[::-1]
    size=f"{width}x{height}"
    entry = legacy_entry(resolutions=[resolution])
    config = OpenBoxConfig(video_generation=VideoGenerationConfig(model=entry.id, models=[entry], dedupe=False))
    ctx = await new_context()
    target = route()
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr("video.providers.generation.configured_target", lambda _model: (target, config.video_generation))

    async def no_selection(_ctx):
        return None

    monkeypatch.setattr(vp, "_session_video_model_id", no_selection)
    monkeypatch.setattr(vp, "_session_video_resolution", no_selection)
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == "POST" and request.url.path == "/v1/videos"
        assert json.loads(request.content)["size"] == size
        return httpx.Response(202, json={"id": f"task-{ctx.user_id}", "status": "queued"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    args = vp.VideoGenerateArgs(action="submit", model=entry.id, prompt="cat", resolution=resolution,
                                ratio=ratio, duration=4, idempotency_key="same")
    first = await vp.execute_generate(args, ctx)
    assert first.metadata["status"] == "queued", first.output
    second = await vp.execute_generate(args, replace(ctx, run_id="new-run"))
    assert second.metadata["idempotent_reuse"] is True
    assert second.metadata["job_id"] == first.metadata["job_id"]
    assert len(calls) == 1


@pytest.mark.parametrize('outcome', ['accepted', 'rejected', 'timeout', 'persist_failure'])
async def test_runninghub_durable_submit_is_single_and_saves_quote(monkeypatch, outcome):
    from billing.media import quote_generation
    from video.providers.runninghub import MODEL
    entry = VideoModelConfig(id=MODEL, channel='runninghub', resolutions=['480p', '768p'],
                             duration_range=(5, 15), supports_smart_duration=False)
    config = OpenBoxConfig(video_generation=VideoGenerationConfig(model=MODEL, models=[entry],
                            default_resolution='768p', default_duration=5, dedupe=False))
    ctx = await new_context()
    target = replace(route(), model=MODEL, channel='runninghub', wire_format='runninghub_v2')
    monkeypatch.setattr('core.config.get_config', lambda: config)
    monkeypatch.setattr('video.providers.generation.configured_target', lambda _model: (target, config.video_generation))
    task_id = str(uuid4().int >> 64)
    if outcome == 'persist_failure':
        original_update = vp._update_job
        writes = 0
        async def fail_first_identity_write(job_id, **kwargs):
            nonlocal writes
            if kwargs.get('provider_task_id'):
                writes += 1
                if writes == 1:
                    raise RuntimeError('temporary DB failure after paid acceptance')
            return await original_update(job_id, **kwargs)
        monkeypatch.setattr('video.jobs.update_job', fail_first_identity_write)
    async def no_selection(_ctx):
        return None
    monkeypatch.setattr(vp, '_session_video_model_id', no_selection)
    monkeypatch.setattr(vp, '_session_video_resolution', no_selection)
    calls = []
    def handler(request):
        calls.append(request)
        assert request.url.path.endswith('/text-to-video')
        if outcome == 'timeout':
            raise httpx.ReadTimeout('SECRET', request=request)
        if outcome == 'rejected':
            return httpx.Response(200, json={'errorCode': '605', 'errorMessage': 'SECRET', 'taskId': None})
        return httpx.Response(200, json={'taskId': task_id, 'status': 'QUEUED'})
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    args = vp.VideoGenerateArgs(action='submit', prompt='小狗玩球', idempotency_key='same')
    first = await vp.execute_generate(args, ctx)
    assert 'SECRET' not in first.output
    job = await vp._owned_job(first.metadata['job_id'], ctx, 'segment')
    price = quote_generation(MODEL, '768p', 5)
    assert job.request_data['billing_quote']['credits'] == str(price.credits)
    if outcome in {'accepted', 'persist_failure'}:
        assert job.provider_task_id == task_id
    elif outcome == 'rejected':
        assert job.status == 'failed' and job.provider_task_id is None
        assert first.metadata['submission_outcome'] == 'rejected'
        # RunningHub 605 is a balance refusal: unavailable, not charged, ask first.
        assert first.metadata['unavailable'] == 'balance'
        assert '未受理，不扣费' in first.output and 'never switch models silently' in first.output
    else:
        assert job.provider_task_id is None and first.metadata['do_not_resubmit'] is True
    again = await vp.execute_generate(args, ctx)
    assert again.metadata['job_id'] == job.id
    assert len(calls) == 1


# ── account refusals: definite, uncharged, and the person decides (2026-10-10) ──
# Seedance answered 403 at submit and the agent silently switched models 5 s
# later; MiniMax answered 429 on several days; RunningHub ran out of balance.


def _refusal(status, *, body=None, headers=None, text=None):
    request = httpx.Request("POST", "https://video.invalid/v1/videos?token=SECRET")
    content = {"text": text} if text is not None else {"json": body or {"error": {"message": "SECRET"}}}
    response = httpx.Response(status, request=request, headers=headers or {}, **content)
    return httpx.HTTPStatusError("SECRET signed URL", request=request, response=response)


@pytest.mark.parametrize("status,body,kind", [
    (401, {"error": {"message": "SECRET invalid token"}}, "permission"),
    (402, {"error": {"message": "SECRET payment required"}}, "balance"),
    (403, {"error": {"message": "SECRET model not enabled for this account"}}, "permission"),
    (403, {"error": {"message": "SECRET 用户额度不足"}}, "balance"),
    (429, {"error": {"message": "SECRET too many requests"}}, "rate_limit"),
    (429, {"error": {"code": "insufficient_quota", "message": "SECRET"}}, "balance"),
])
def test_account_refusals_are_definite_and_uncharged(status, body, kind):
    detail = providers.submission_rejection(_refusal(status, body=body))
    assert detail["submission_outcome"] == "rejected"
    assert (detail["unavailable"], detail["http_status"]) == (kind, status)
    assert detail["retryable"] is (kind == "rate_limit")
    assert "未受理，不扣费" in detail["message"]
    assert "SECRET" not in json.dumps(detail, ensure_ascii=False)


def test_an_html_refusal_page_still_classifies_by_status():
    detail = providers.submission_rejection(_refusal(403, text="<html><h1>403 Forbidden</h1>SECRET</html>"))
    assert detail["unavailable"] == "permission" and "SECRET" not in json.dumps(detail)


@pytest.mark.parametrize("body", [{"id": "task_123", "error": {"message": "slow down"}},
                                  {"data": {"task_id": "t-9"}}])
@pytest.mark.parametrize("status", [403, 429])
def test_a_refusal_that_names_a_task_stays_ambiguous(body, status):
    assert providers.submission_rejection(_refusal(status, body=body)) is None


def test_only_a_clean_rate_limit_earns_one_short_automatic_retry():
    assert providers.submission_retry_delay(_refusal(429)) == providers.RATE_LIMIT_RETRY_SECONDS
    assert providers.submission_retry_delay(_refusal(429, headers={"Retry-After": "2"})) == 2.0
    assert providers.submission_retry_delay(_refusal(429, headers={"Retry-After": "120"})) is None
    assert providers.submission_retry_delay(_refusal(429, body={"error": {"code": "insufficient_quota"}})) is None
    assert providers.submission_retry_delay(_refusal(429, body={"id": "task_1"})) is None
    assert providers.submission_retry_delay(_refusal(403)) is None
    assert providers.submission_retry_delay(httpx.ReadTimeout("slow")) is None


def _gateway_config(key: str) -> OpenBoxConfig:
    """Two credentials, so alternatives can prefer another account's route."""
    return OpenBoxConfig.model_validate({
        "provider": {"gw": {"api_key": f"gw-{key}", "base_url": "https://gw.invalid"},
                     "other": {"api_key": f"other-{key}", "base_url": "https://other.invalid"}},
        "video_generation": {
            "model": "MiniMax-H3", "dedupe": False, "channel_providers": {"sd2": "gw"},
            "models": [
                {"id": "MiniMax-H3", "channel": "sd2", "wire_shape": "size", "resolutions": ["720p"],
                 "ratios": ["9:16", "16:9"], "duration_range": [4, 15]},
                {"id": "wan3.0-video", "channel": "sd2", "wire_shape": "metadata",
                 "resolutions": ["480p", "720p", "1080p"], "duration_range": [2, 30]},
                {"id": "wan3.0-video-prime", "name": "Wan 3.0 Prime", "channel": "sd2", "provider": "other",
                 "wire_shape": "metadata", "resolutions": ["720p", "1080p"], "duration_range": [2, 30]},
            ]},
    })


def _gateway_env(monkeypatch, handler) -> OpenBoxConfig:
    config = _gateway_config(uuid4().hex)
    monkeypatch.setattr("core.config.get_config", lambda: config)

    async def no_selection(_ctx):
        return None

    monkeypatch.setattr(vp, "_session_video_model_id", no_selection)
    monkeypatch.setattr(vp, "_session_video_resolution", no_selection)
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    return config


SHOT = dict(action="submit", prompt="cat", resolution="720p", ratio="9:16", duration=5)


@pytest.mark.asyncio
async def test_permission_refusal_asks_before_switching_and_marks_the_model(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(403, json={"error": {"message": "SECRET: token cannot use MiniMax-H3"}})

    _gateway_env(monkeypatch, handler)
    ctx = await new_context()
    first = await vp.execute_generate(vp.VideoGenerateArgs(**SHOT, idempotency_key="one"), ctx)

    assert first.title == "Video model unavailable"
    assert first.metadata["submission_outcome"] == "rejected"
    assert (first.metadata["unavailable"], first.metadata["code"]) == ("permission", "video_provider_permission_denied")
    assert "未受理，不扣费" in first.output and "MiniMax-H3 暂不可用" in first.output
    assert "never switch models silently" in first.output and "Ask the" in first.output
    # Another account's route first, then the same gateway; each priced.
    assert [item["model"] for item in first.metadata["alternatives"]] == ["wan3.0-video-prime", "wan3.0-video"]
    # The current T1 catalogue quotes sale prices, not the provider's cost.
    assert "wan3.0-video-prime (Wan 3.0 Prime) 720p 5s" in first.output
    assert "wan3.0-video (wan3.0-video) 720p 5s" in first.output
    assert "SECRET" not in first.output and "SECRET" not in json.dumps(first.metadata, ensure_ascii=False)
    job = await vp._owned_job(first.metadata["job_id"], ctx, "segment")
    assert job.status == "failed" and job.result_data["submit_error"]["unavailable"] == "permission"

    # The same model in the same run is refused locally, with the same question.
    again = await vp.execute_generate(vp.VideoGenerateArgs(**SHOT, idempotency_key="two"), ctx)
    assert again.metadata["submission_blocked"] is True and len(calls) == 1
    assert "Ask the" in again.output

    models = await vp.execute_generate(vp.VideoGenerateArgs(action="models"), ctx)
    rows = {line.split()[0]: line for line in models.output.splitlines() if line.startswith("  id=")}
    assert "暂不可用" in rows["id=MiniMax-H3"] and "暂不可用" not in rows["id=wan3.0-video"]
    assert models.metadata["unavailable_models"] == ["MiniMax-H3"]
    estimate = await vp.execute_generate(vp.VideoGenerateArgs(
        action="validate", prompt="cat", resolution="720p", ratio="9:16", duration=5), ctx)
    assert estimate.metadata["model_unavailable"] is True and "暂不可用" in estimate.output


@pytest.mark.asyncio
async def test_a_clean_rate_limit_is_retried_once_then_the_person_decides(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"error": {"message": "SECRET slow down"}})

    _gateway_env(monkeypatch, handler)
    monkeypatch.setattr(providers, "RATE_LIMIT_RETRY_SECONDS", 0.01)
    ctx = await new_context()
    result = await vp.execute_generate(vp.VideoGenerateArgs(**SHOT, idempotency_key="busy"), ctx)

    assert len(calls) == 2
    assert result.metadata["unavailable"] == "rate_limit" and result.metadata["auto_retried"] is True
    assert "retried once" in result.output and "未受理，不扣费" in result.output
    job = await vp._owned_job(result.metadata["job_id"], ctx, "segment")
    assert job.result_data["submit_error"]["code"] == "video_provider_rate_limited"
    # A rate limit is not an account problem: the menu does not mark the model.
    models = await vp.execute_generate(vp.VideoGenerateArgs(action="models"), ctx)
    assert models.metadata["unavailable_models"] == []


@pytest.mark.asyncio
async def test_a_rate_limit_that_clears_on_the_retry_submits_one_task(monkeypatch):
    answers = [httpx.Response(429, json={"error": {"message": "busy"}}),
               httpx.Response(202, json={"id": "task-after-wait", "status": "queued"})]
    calls = []

    def handler(request):
        calls.append(request)
        return answers[len(calls) - 1]

    _gateway_env(monkeypatch, handler)
    monkeypatch.setattr(providers, "RATE_LIMIT_RETRY_SECONDS", 0.01)
    ctx = await new_context()
    result = await vp.execute_generate(vp.VideoGenerateArgs(**SHOT, idempotency_key="later"), ctx)

    assert result.metadata["status"] == "queued" and len(calls) == 2
    job = await vp._owned_job(result.metadata["job_id"], ctx, "segment")
    assert job.provider_task_id == "task-after-wait"


@pytest.mark.parametrize("recovers,legacy", [(True, False), (False, False), (False, True)])
async def test_jusuanhub_safety_outage_retries_the_original_submission(monkeypatch, recovers, legacy):
    from datetime import datetime, timezone
    calls = []
    request_id = "req_01a22f7d-63a6-7b34-a8a5-7448240c0bdc"
    # Provider task IDs bind to one receipt per route, and cases share the database.
    task_id = "job-after-wait-" + uuid4().hex

    def handler(request):
        calls.append(request)
        if len(calls) == (2 if recovers else 3):
            return httpx.Response(202, json={"task_id": task_id})
        return httpx.Response(503, json={"request_id": request_id, "error": {
            "code": "request_failed", "message": "内容安全检查暂不可用，请稍后重试。",
        }})

    _gateway_env(monkeypatch, handler)
    model = "JusuanHub-MiniMax-H3"
    config = OpenBoxConfig(
        provider={"jusuanhub": {"api_key": "test-only", "base_url": "https://jusuanhub.invalid"}},
        video_generation={"model": model, "dedupe": False,
                          "models": [{"id": model, "channel": "jusuanhub", "provider": "jusuanhub",
                                      "resolutions": ["768p"], "duration_range": [5, 15]}]},
    )
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr(providers, "JUSUANHUB_SAFETY_RETRY_SECONDS", 0.01)
    ctx = await new_context()
    args = {**SHOT, "model": model, "resolution": "768p", "idempotency_key": "same-shot"}
    if legacy:
        # Stored by an older build whose resolver appended a spoken label to native dialogue.
        args.update(prompt="(S1) says <d>[Chinese] 好。</d>", spoken_line="好。")
        current = vp.resolve_spoken_line
        monkeypatch.setattr(vp, "resolve_spoken_line", lambda prompt, **kw: (prompt + "\n口播台词：好。", "好。"))
    result = await vp.execute_generate(vp.VideoGenerateArgs(**args), ctx)
    if legacy:
        monkeypatch.setattr(vp, "resolve_spoken_line", current)
    job = await vp._owned_job(result.metadata["job_id"], ctx, "segment")

    assert len(calls) == 2 and calls[0].content == calls[1].content
    assert calls[0].headers["Idempotency-Key"] == calls[1].headers["Idempotency-Key"] == job.id
    if recovers:
        assert job.provider_task_id == task_id
        return
    assert not job.provider_task_id
    assert result.metadata["submission_outcome"] == "rejected"
    assert result.metadata["provider_request_id"] == request_id
    assert "未受理、未扣费" in result.output
    retry_args = vp.VideoGenerateArgs(action="retry_rejected", job_id=job.id)
    denied = await vp.execute_generate(retry_args, ctx)
    assert denied.title == "Video retry unavailable" and len(calls) == 2

    # The App's Retry on the same render lists the refused shot for the next run.
    from db.base import get_db_session
    from db.models.session import Session
    async with get_db_session() as db:
        now = datetime.now(timezone.utc)
        db.add(Session(id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                       project_id=ctx.project_id, status="idle", light_entry="video", model=config.model,
                       light_production={"run": {"retry_rejected_jobs": [job.id]}},
                       created_at=now, updated_at=now))
    new_run = replace(ctx, run_id="explicit-retry")
    set_guided_video_render(new_run, True)
    resumed = await vp.execute_generate(retry_args, new_run)
    if legacy:
        # A corrected prompt is a different payload: a new key, never the refused one.
        new_id = resumed.metadata["job_id"]
        assert new_id != job.id and calls[2].headers["Idempotency-Key"] == new_id
        assert json.loads(calls[2].content)["content"][0]["text"] == args["prompt"]
        assert (await vp.execute_generate(retry_args, new_run)).metadata["job_id"] == new_id
        assert len(calls) == 3
        return
    assert resumed.metadata["job_id"] == job.id and len(calls) == 3
    assert calls[0].content == calls[2].content
    assert calls[2].headers["Idempotency-Key"] == job.id
    recovered = await vp._owned_job(job.id, ctx, "segment")
    assert recovered.provider_task_id == task_id
    assert recovered.request_data["submit_run_id"] == "explicit-retry"
    # Once reopened it is no longer a refusal, so a second Retry call cannot replay it.
    again = await vp.execute_generate(retry_args, new_run)
    assert again.title == "Video retry unavailable" and len(calls) == 3


def test_jusuanhub_only_retries_an_explicit_safety_outage_without_a_task():
    recognized = {"error": {"code": "content_safety_unavailable"}}
    assert providers.submission_retry_delay(_refusal(503, body=recognized), channel="jusuanhub") == 5
    assert providers.submission_retry_delay(_refusal(503, body=recognized, headers={"Retry-After": "8"}),
                                            channel="jusuanhub") == 8
    assert providers.submission_retry_delay(_refusal(503, body=recognized, headers={"Retry-After": "30"}),
                                            channel="jusuanhub") is None
    assert providers.submission_retry_delay(_refusal(503, body=recognized), channel="dashscope") is None
    for body in ({"error": {"code": "content_safety_blocked"}},
                 {"error": {"code": "gateway_unavailable"}},
                 {**recognized, "task": {"id": "existing-task"}}):
        assert providers.submission_rejection(_refusal(503, body=body), channel="jusuanhub") is None


@pytest.mark.asyncio
async def test_only_recent_account_refusals_on_the_current_route_mark_a_model():
    from datetime import datetime, timedelta, timezone
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    config = _gateway_config(uuid4().hex)
    ctx = await new_context()
    now = datetime.now(timezone.utc)

    def refused(model, kind, *, minutes, route_config=config):
        fingerprint = providers.provider_route_fingerprint(providers.resolve_route(model, route_config))
        at = now - timedelta(minutes=minutes)
        return VideoJob(id="video-" + uuid4().hex, user_id=ctx.user_id, session_id=ctx.session_id,
                        kind="segment", model=model, idempotency_key=uuid4().hex, status="failed",
                        request_data={"provider_route_fingerprint": fingerprint},
                        result_data={"submit_error": {"submission_outcome": "rejected", "unavailable": kind}},
                        created_at=at, updated_at=at)

    async with get_db_session() as db:
        db.add_all([
            refused("MiniMax-H3", "permission", minutes=5),
            refused("wan3.0-video", "rate_limit", minutes=1),           # transient, not a mark
            refused("wan3.0-video-prime", "balance", minutes=45),       # outside the window
        ])
        await db.commit()

    marks = await vp._recently_unavailable_models(config)
    assert set(marks) == {"MiniMax-H3"} and marks["MiniMax-H3"]["reason"] == "permission"
    assert "5 分钟前" in vp._availability_text(marks["MiniMax-H3"])
    # A replaced credential is another route: the old refusal no longer applies.
    assert await vp._recently_unavailable_models(_gateway_config(uuid4().hex)) == {}


@pytest.mark.parametrize("initial_rate_limit", [False, True])
@pytest.mark.parametrize("receipt", [{"task": {"id": "task_original"}}, {"id": "task_original", "task_id": "obsolete"}])
async def test_rate_limit_handle_is_only_a_reconciliation_hint(monkeypatch, initial_rate_limit, receipt):
    calls = []

    def handler(request):
        calls.append(request.method)
        if initial_rate_limit and len(calls) == 1:
            return httpx.Response(429, json={})
        return httpx.Response(429, json=receipt)

    _gateway_env(monkeypatch, handler)
    monkeypatch.setattr(providers, "RATE_LIMIT_RETRY_SECONDS", 0.01)
    ctx = await new_context()
    args = vp.VideoGenerateArgs(**SHOT, idempotency_key="task-on-429")
    result = await vp.execute_generate(args, ctx)
    job = await vp._owned_job(result.metadata["job_id"], ctx, "segment")
    assert calls == (["POST", "POST"] if initial_rate_limit else ["POST"])
    assert job.provider_task_id is None and job.result_data["candidate_task_id"] == "task_original"
    assert result.metadata["submission_outcome"] == "ambiguous"
    assert "task_original" not in result.output
    before = list(calls)
    again = await vp.execute_generate(args, ctx)
    assert again.metadata["job_id"] == job.id and calls == before


@pytest.mark.parametrize("cancel_count", [1, 2])
@pytest.mark.parametrize("acknowledged", [True, False])
async def test_turn_cancellation_drains_only_the_admitted_generation(monkeypatch, cancel_count, acknowledged):
    import asyncio
    started, acknowledge = asyncio.Event(), asyncio.Event()
    calls = []

    async def handler(request):
        calls.append(request.method)
        started.set()
        await acknowledge.wait()
        if acknowledged:
            return httpx.Response(200, json={"id": "task_accepted", "status": "queued"})
        return httpx.Response(429, json={"task": {"id": "unverified"}})

    _gateway_env(monkeypatch, handler)
    ctx = await new_context()
    args = vp.VideoGenerateArgs(**SHOT, idempotency_key="cancel-during-post")
    turn = asyncio.create_task(vp.execute_generate(args, ctx))
    try:
        await asyncio.wait_for(started.wait(), 5)
        for _ in range(cancel_count):
            turn.cancel()
            await asyncio.sleep(0)
    finally:
        acknowledge.set()
    with pytest.raises(asyncio.CancelledError):
        await turn
    receipt = await vp.video_generate_tool.interrupted_receipt(args.model_dump(), ctx, "part")
    job = await vp._owned_job(receipt.metadata["job_id"], ctx, "segment")
    assert job.provider_task_id == ("task_accepted" if acknowledged else None)
    assert job.status == ("queued" if acknowledged else "failed")
    assert bool(receipt.metadata.get("outcome_unknown")) == (not acknowledged)
    assert calls == ["POST"]


@pytest.mark.parametrize("body", [
    json.dumps({"task": {"id": "accepted-video"}, "details": "x" * 17_000}).encode(),
    b'{"task":{"id":"accepted-video"',
], ids=["large-response", "truncated-response"])
async def test_unreadable_rate_limit_never_replays_paid_submission(monkeypatch, body):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(429, content=body, headers={"Content-Type": "application/json"})

    _gateway_env(monkeypatch, handler)
    monkeypatch.setattr(providers, "RATE_LIMIT_RETRY_SECONDS", 0.01)
    result = await vp.execute_generate(vp.VideoGenerateArgs(**SHOT, idempotency_key="ambiguous-429"), await new_context())
    assert calls == ["POST"]
    assert result.metadata["outcome_unknown"] and result.metadata["do_not_retry"]


@pytest.mark.parametrize("channel,body,expected", [
    ("dashscope", {"output": {"task_id": "wan-task"}}, "wan-task"),
    ("jusuanhub", {"task_id": "video-123"}, "video-123"),
    ("runninghub", {"taskId": 123}, "123"),
    ("sd2", {"id": "task_123", "task_id": "replaced"}, "task_123"),
    ("sd2", {"id": "req_123"}, None),
    ("dashscope", {"task": {"id": "different"}, "output": {"task_id": "wan-task"}}, None),
    ("dashscope", {"output": {"task_id": True}}, None),
])
def test_429_task_handle_follows_the_original_channel(channel, body, expected):
    error = _refusal(429, body=body)
    assert providers.rate_limit_task_id(error, channel=channel) == expected


@pytest.mark.parametrize("status", [429, 503])
def test_nested_task_receipt_prevents_a_second_paid_post(status):
    receipt = {"error": {"code": "content_safety_unavailable"}, "data": {"task": {"id": "video-013"}}}
    failure = _refusal(status, body=receipt)
    assert providers.submission_retry_delay(failure, channel="jusuanhub") is None
    assert providers.submission_rejection(failure, channel="jusuanhub") is None


def test_rate_limit_handle_fits_the_durable_task_column():
    from db.models.video_job import VideoJob
    maximum = VideoJob.__table__.c.provider_task_id.type.length
    for size in (maximum, maximum + 1):
        value = "v" * size
        error = _refusal(429, body={"task": {"id": value}})
        assert providers.rate_limit_task_id(error, channel="jusuanhub") == (value if size == maximum else None)
        assert providers.submission_retry_delay(error, channel="jusuanhub") is None


@pytest.mark.parametrize("reserve_output", [False, True])
@pytest.mark.parametrize("same_request", [False, True])
async def test_concurrent_job_reservations_validate_the_winning_request(monkeypatch, reserve_output, same_request):
    from contextlib import asynccontextmanager
    from db import base
    from video import jobs

    ctx = await new_context()
    params = dict(ctx=ctx, kind="analyze", idempotency_key="reserved-on-race", model=None,
                  prompt=None, request_data={}, filename=None, reserve_output=reserve_output)
    original_session = base.get_db_session
    insert_after_lookup = True
    winner = None

    @asynccontextmanager
    async def interleave():
        nonlocal insert_after_lookup, winner
        async with original_session() as db:
            yield db
        if insert_after_lookup:
            insert_after_lookup = False
            winner, _, _ = await jobs.create_pending_job(**params, request_hash="original")

    monkeypatch.setattr(base, "get_db_session", interleave)
    if same_request:
        job, _, created = await jobs.create_pending_job(**params, request_hash="original")
        assert not created and job.id == winner.id
    else:
        with pytest.raises(providers.VideoRequestError, match="idempotency key conflict"):
            await jobs.create_pending_job(**params, request_hash="different")


@pytest.mark.parametrize(("status", "blocks_other"), [(422, False), (403, True)])
async def test_guided_rejection_scope_uses_shot_or_route(monkeypatch, status, blocks_other):
    from datetime import datetime, timezone
    from agent.extensions import set_plugin_state
    from db.base import get_db_session
    from db.models.session import Session

    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(status, json={"error": {"message": "model request rejected"}})
        return httpx.Response(202, json={"task_id": "accepted-shot-10"})

    _gateway_env(monkeypatch, handler)
    model = "JusuanHub-MiniMax-H3"
    cfg = OpenBoxConfig(provider={"jusuanhub": {"api_key": "test", "base_url": "https://mock.invalid"}},
                        video_generation={"model": model, "dedupe": False, "models": [
                            {"id": model, "channel": "jusuanhub", "provider": "jusuanhub",
                             "resolutions": ["768p"], "duration_range": [5, 15]}]})
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    ctx = await new_context()
    set_guided_video_render(ctx, True)
    set_plugin_state(ctx, "video.guided_cloud_route", (model, "768p"))
    prefix = f"light:{ctx.session_id}:1"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                       project_id=ctx.project_id, created_at=now, updated_at=now, light_entry="video",
                       video_model=model, video_resolution="768p", light_production={"template": "ad", "run": {
                           "action": "render", "perfect_film": False, "job_prefix": prefix}}))

    async def shot(number):
        args = vp.VideoGenerateArgs(**{**SHOT, "model": model, "resolution": "768p", "shot": number,
                                      "prompt": f"Nature scene {number}", "idempotency_key": f"{prefix}:shot{number}"})
        return await vp.execute_generate(args, ctx)

    first, second = await shot(9), await shot(10)
    assert first.metadata["submission_outcome"] == "rejected"
    if blocks_other:
        assert second.metadata["submission_blocked"] and second.metadata["job_id"] == first.metadata["job_id"]
        assert len(calls) == 1
    else:
        assert "Other approved shots may continue" in first.output
        assert second.metadata["job_id"] != first.metadata["job_id"] and not second.metadata.get("error")
        assert len(calls) == 2

async def test_successful_receipt_cannot_claim_another_jobs_reconciled_task(monkeypatch):
    from video.reconcile_submission import reconcile
    handle = "task-" + uuid4().hex
    posts = []

    def provider(request):
        if request.method == "GET":
            return httpx.Response(200, json={"id": handle, "status": "in_progress"})
        posts.append(request)
        if len(posts) == 1:
            raise httpx.ReadTimeout("lost acknowledgement", request=request)
        return httpx.Response(202, json={"id": handle, "status": "queued"})

    _gateway_env(monkeypatch, provider)
    ctx = await new_context()
    first = vp.VideoGenerateArgs(**SHOT, idempotency_key="first")
    original = await vp.execute_generate(first, ctx)
    original_id = original.metadata["job_id"]
    assert original.metadata["outcome_unknown"]
    await reconcile(ctx.user_id, original_id, task_id=handle, evidence="first provider ledger entry")
    second = first.model_copy(update={"prompt": "another landscape", "idempotency_key": "second"})
    conflict = await vp.execute_generate(second, ctx)
    second_id = conflict.metadata["job_id"]
    assert second_id != original_id and conflict.metadata["outcome_unknown"]
    unresolved = await reconcile(ctx.user_id, second_id)
    assert unresolved["provider_task_id"] is None and unresolved["candidate_task_id"] == handle
    assert (await vp._owned_job(original_id, ctx, "segment")).provider_task_id == handle
    replay = await vp.execute_generate(second, ctx)
    assert replay.metadata["job_id"] == second_id and replay.metadata["do_not_resubmit"]
    assert len(posts) == 2
