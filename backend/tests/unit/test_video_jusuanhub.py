"""星海云 H3 request validation and asynchronous provider contract."""

import json

import httpx
import pytest

from core.config import OpenBoxConfig
from video.providers import generation, jusuanhub as video_jusuanhub, router as video_providers
from video.tools.production import VideoGenerateArgs


#: Both resellers of the H3 V2 endpoints share this channel.
PROVIDERS = {video_jusuanhub.MODEL: ("jusuanhub", "https://api.jusuanhub.com"),
             video_jusuanhub.METASO_MODEL: ("metaso", "https://metaso.cn/api/minimax")}


@pytest.fixture
def route(monkeypatch, request):
    model = getattr(request, "param", video_jusuanhub.MODEL)
    provider, base_url = PROVIDERS[model]
    config = OpenBoxConfig(
        provider={provider: {"api_key": "test-only", "base_url": base_url}},
        video_generation={"model": model, "default_resolution": "768p", "daily_job_limit": 0,
                          "models": [{"id": model, "channel": "jusuanhub", "provider": provider}]},
    )
    monkeypatch.setattr("core.config.get_config", lambda: config)
    return video_providers.resolve_route(model, config)


def payload(route, **changes):
    args = dict(prompt="Raindrops fall into a pond", refs=[], resolution="768p", ratio="9:16",
                duration=5, generate_audio=True, watermark=False)
    return generation.build_request(route, **(args | changes))


def reference(kind, role):
    return {"kind": kind, "role": role, "url": f"https://assets.example/{role}"}


def test_payload_preserves_the_provider_model_and_approved_reference_roles(route):
    visual = reference("video", "reference_video")
    audio = reference("audio", "reference_audio")
    path, body = payload(route, refs=[visual, audio])

    assert route.model == video_jusuanhub.MODEL
    assert route.wire_format == "jusuanhub_v2"
    assert path == "/v2/video_generation"
    assert body == {
        "model": "MiniMax-H3", "resolution": "768P", "ratio": "9:16", "duration": 5,
        "optimizePrompt": False, "content": [
            {"type": "text", "text": "Raindrops fall into a pond"},
            {"type": "video_url", "role": "reference_video", "video_url": {"url": visual["url"]}},
            {"type": "audio_url", "role": "reference_audio", "audio_url": {"url": audio["url"]}},
        ],
    }


@pytest.mark.parametrize("changes", [
    {"resolution": "2k"}, {"resolution": "4k"}, {"ratio": "adaptive"}, {"duration": 4}, {"generate_audio": False},
    {"watermark": True}, {"refs": [reference("audio", "reference_audio")]},
    {"refs": [reference("image", "last_frame")]},
    {"refs": [reference("image", "first_frame"), reference("image", "reference_image")]},
    {"refs": [reference("video", "reference_video")] * 2},
])
def test_refuses_unsupported_requests_before_submission(route, changes):
    with pytest.raises(video_providers.VideoRequestError):
        payload(route, **changes)


@pytest.mark.parametrize("resolution", ["544p", "768p", "1080p"])
async def test_submit_and_poll_use_one_identity_and_return_a_ticketed_url(route, monkeypatch, resolution):
    ticketed_url = "https://api.jusuanhub.com/v2/video_generation/results/asset/content?ticket=redacted"
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer test-only"
        if request.method == "POST":
            assert request.url.path == "/v2/video_generation"
            assert request.headers["Idempotency-Key"] == "openbox-job"
            assert json.loads(request.content)["resolution"] == resolution.upper()
            return httpx.Response(202, json={"task_id": "star-job"})
        assert request.url.path == "/v2/query/video_generation/star-job"
        return httpx.Response(200, json={"task": {"id": "star-job", "status": "succeeded",
            "content": {"url": ticketed_url}, "usage": {"output_seconds": 5.167}}})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    requested = VideoGenerateArgs(action="validate", prompt="Raindrops", resolution=resolution)
    path, body = payload(route, resolution=requested.resolution)
    accepted = await generation.dispatch(route, path, body, job_id="openbox-job")
    task_id = video_providers.extract_task_id(route, accepted)
    result = await generation.provider_status(route, task_id)

    assert generation.provider_state(result, route) == "completed"
    assert generation.provider_video_url(result, route) == ticketed_url
    assert result["usage"]["output_seconds"] == 5.167
    assert len(requests) == 2


async def test_paid_tool_reuses_the_job_key_and_polls_the_owned_task(route, monkeypatch):
    from tests.unit.test_video_fresh_generation import _context
    from video import jobs
    from video.tools.production import video_generate_tool

    submissions = []
    def handle(request):
        if request.method == "POST":
            submissions.append(request.headers["Idempotency-Key"])
            return httpx.Response(202, json={"task_id": "accepted-once"})
        assert request.url.path == "/v2/query/video_generation/accepted-once"
        return httpx.Response(200, json={"task": {"id": "accepted-once", "status": "running"}})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr("core.oss.get_oss", lambda: object())
    ctx = await _context()
    args = VideoGenerateArgs(action="submit", model=route.model, prompt="A market opens at sunrise.",
                             ratio="9:16", resolution="768p", duration=5, generate_audio=True,
                             watermark=False, idempotency_key="take:shot1")
    first = await video_generate_tool.execute(args, ctx)
    assert first.metadata.get("status") == "in_progress", first.output
    job = await jobs.owned_job(first.metadata["job_id"], ctx, "segment")
    assert job.provider_task_id == "accepted-once"
    again = await video_generate_tool.execute(args, ctx)
    assert again.metadata.get("job_id") == job.id, again.output
    status = await video_generate_tool.execute(VideoGenerateArgs(action="status", job_id=job.id), ctx)
    assert status.metadata.get("status") == "in_progress", status.output
    assert submissions == [job.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", sorted(video_jusuanhub.MODELS), indirect=True)
async def test_confirmed_cloud_render_scopes_model_listing_and_refuses_switch_without_a_card(route, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from light.workflow import ProductionTurn
    from models.message import TextPart
    from tool.framework.tool import ToolContext
    from video.tools import model_card, production

    session = SimpleNamespace(id="test-guided", light_entry="video", video_resolution="768p", light_production={
        "run": {"action": "render", "video_model": route.model, "video_resolution": "768p"}})
    message = SimpleNamespace(parts=[TextPart(text="生成", origin="human", origin_ref={
        "entrypoint": "light_production", "action": "render"})])
    ctx = ToolContext(session_id=session.id, user_id="owner")
    ProductionTurn(session, message).bind_context(ctx)
    monkeypatch.setattr(production, "_recently_unavailable_models", AsyncMock(return_value={}))
    monkeypatch.setattr(model_card, "session_state", AsyncMock(return_value=(session, "other-model", "720p")))
    switch = AsyncMock()
    monkeypatch.setattr(model_card, "ask_switch", switch)
    result = await production.execute_generate(VideoGenerateArgs(action="models"), ctx)
    assert result.metadata["models"] == [route.model] and "default_model=" not in result.output
    approved = await production._resolve_open_submission(VideoGenerateArgs(action="validate", prompt="小猫散步", duration=5), ctx)
    assert approved["model"] == route.model and approved["resolution"] == "768p"
    assert approved["generate_audio"] and not approved["watermark"]
    for invalid in ({"h3_profile": "poster"}, {"model": "another-provider"}, {"resolution": "1080p"}):
        with pytest.raises(RuntimeError):
            await production._resolve_open_submission(VideoGenerateArgs(action="validate", prompt="小猫散步", **invalid), ctx)
    switch.assert_not_awaited()
