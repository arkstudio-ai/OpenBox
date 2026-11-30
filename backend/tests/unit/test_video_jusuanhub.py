"""星海云 H3 request validation and asynchronous provider contract."""

import json

import httpx
import pytest

from core.config import OpenBoxConfig
from tool import video_jusuanhub, video_providers
from tool.video_production import VideoGenerateArgs


@pytest.fixture
def route():
    model = video_jusuanhub.MODEL
    config = OpenBoxConfig(
        provider={"jusuanhub": {"api_key": "test-only", "base_url": "https://api.jusuanhub.com"}},
        video_generation={"models": [{"id": model, "channel": "jusuanhub", "provider": "jusuanhub"}]},
    )
    return video_providers.resolve_route(model, config)


def payload(route, **changes):
    args = dict(prompt="Raindrops fall into a pond", refs=[], resolution="768p", ratio="9:16",
                duration=5, generate_audio=True, watermark=False)
    return video_providers.build_payload(route, **(args | changes))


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
    accepted = await video_providers.submit(route, path, body, idempotency_key="openbox-job")
    task_id = video_providers.extract_task_id(route, accepted)
    result = await video_providers.status(route, task_id)

    assert video_providers.normalize_state(route, result) == "completed"
    assert video_providers.result_video_url(route, result) == ticketed_url
    assert result["usage"]["output_seconds"] == 5.167
    assert len(requests) == 2
