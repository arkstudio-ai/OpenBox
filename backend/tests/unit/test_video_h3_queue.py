"""H3 queue state transitions without making any paid requests."""

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from task_queue.registry import TaskRegistry
from tool import video_production as vp
from tool import video_providers
from video import h3_queue, job_recovery


@pytest.mark.parametrize(
    "provider,model,queue",
    [
        ("metaso", "Metaso-MiniMax-H3", "metaso-video"),
        ("jusuanhub", "JusuanHub-MiniMax-H3", "jusuanhub-video"),
    ],
)
def test_h3_route_uses_its_own_queue(monkeypatch, provider, model, queue):
    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "1")
    monkeypatch.delenv("OPENBOX_METASO_QUEUE_CONCURRENCY", raising=False)
    monkeypatch.delenv("OPENBOX_JUSUANHUB_QUEUE_CONCURRENCY", raising=False)
    route = SimpleNamespace(provider=provider, model=model, channel="jusuanhub")
    assert h3_queue.configured_for(route)
    assert h3_queue._route_for(route).queue == queue
    assert (
        h3_queue._route_for(
            SimpleNamespace(provider="relay", model=model, channel="jusuanhub")
        )
        is None
    )
    registry = TaskRegistry()
    h3_queue.register(registry)
    spec = registry.queue(queue)
    assert spec.concurrency == spec.max_dynamic_concurrency == 15


def test_legacy_metaso_marker_and_toggle_remain_valid(monkeypatch):
    monkeypatch.delenv("OPENBOX_H3_QUEUE_ENABLED", raising=False)
    monkeypatch.setenv("OPENBOX_METASO_QUEUE_ENABLED", "1")
    assert h3_queue.configured_for(
        SimpleNamespace(
            model="Metaso-MiniMax-H3", provider="metaso", channel="jusuanhub"
        )
    )
    assert not h3_queue.configured_for(
        SimpleNamespace(
            model="JusuanHub-MiniMax-H3", provider="jusuanhub", channel="jusuanhub"
        )
    )
    assert h3_queue.owns(
        SimpleNamespace(request_data={"metaso_queue_task_id": str(uuid4())})
    )


async def test_interrupted_submit_keeps_slot_and_does_not_post(monkeypatch):
    job = SimpleNamespace(
        id="video-interrupted", status="submitting", provider_task_id=None
    )

    async def load(*_args):
        return job

    async def update(_id, *, error, **_kwargs):
        job.error = error

    def refuse_route(*_args):
        raise AssertionError("An interrupted POST must not use the submit path again")

    monkeypatch.setattr(h3_queue, "_load", load)
    monkeypatch.setattr(vp, "_update_job", update)
    monkeypatch.setattr(vp, "_configured_target", refuse_route)
    assert await h3_queue._dispatch(str(uuid4()), "workspace", job.id, 1) == "unknown"
    assert "Reconcile" in job.error


@pytest.mark.parametrize(
    "provider,model,http_status,response_body,retry_after,expected_delay",
    [
        (
            "metaso",
            "Metaso-MiniMax-H3",
            429,
            {"error": {"message": "concurrent task limit reached (1002)"}},
            {},
            15,
        ),
        (
            "jusuanhub",
            "JusuanHub-MiniMax-H3",
            503,
            {"error": {"code": "content_safety_unavailable"}},
            {"Retry-After": "7"},
            7,
        ),
    ],
)
async def test_confirmed_rejection_retries_with_original_provider_key(
    monkeypatch,
    provider,
    model,
    http_status,
    response_body,
    retry_after,
    expected_delay,
):
    route = video_providers.VideoRoute(
        provider=provider,
        model=model,
        api_key="unit-test",
        base_url=f"https://{provider}.invalid",
        submit_timeout_seconds=5,
        status_timeout_seconds=5,
        channel="jusuanhub",
        wire_format="jusuanhub_v2",
    )
    job = SimpleNamespace(
        id="video-rate-limited",
        status=h3_queue.WAITING,
        provider_task_id=None,
        model=route.model,
        project_id="project",
        session_id="session",
        user_id="user",
        request_data={
            "provider_route_fingerprint": video_providers.provider_route_fingerprint(
                route
            )
        },
    )
    sent = []
    waits = []

    async def load(*_args):
        return job

    async def update(_id, *, expected_statuses, **values):
        assert job.status in expected_statuses
        for key, value in values.items():
            setattr(job, key, value)
        return True

    async def no_legacy(*_args):
        return False

    async def payload(*_args):
        return "/v2/video_generation", {"duration": 5}, {}

    async def submit(_route, path, body, *, idempotency_key):
        sent.append((idempotency_key, body))
        if len(sent) == 1:
            response = httpx.Response(
                http_status,
                json=response_body,
                headers=retry_after,
                request=httpx.Request("POST", route.base_url + path),
            )
            response.raise_for_status()
        return {"task_id": "provider-accepted"}

    async def sleep(seconds):
        if not waits:
            assert job.status == h3_queue.WAITING and job.provider_task_id is None
        waits.append(seconds)

    async def poll(*_args):
        assert job.provider_task_id == "provider-accepted"
        return "completed"

    monkeypatch.setattr(h3_queue, "_load", load)
    monkeypatch.setattr(h3_queue, "_payload", payload)
    monkeypatch.setattr(h3_queue, "_legacy_in_flight", no_legacy)
    monkeypatch.setattr(vp, "_configured_target", lambda _model: (route, None))
    monkeypatch.setattr(vp, "_update_job", update)
    monkeypatch.setattr(video_providers, "submit", submit)
    monkeypatch.setattr(h3_queue.DBOS, "sleep_async", sleep)
    monkeypatch.setattr(h3_queue, "_poll", poll)
    ctx = h3_queue.TaskContext(uuid4(), "workspace", job.id)
    result = await h3_queue.generate(ctx, h3_queue.Payload(job_id=job.id))
    assert result == {"job_id": job.id, "status": "completed"}
    assert waits == [expected_delay, 5]
    assert sent == [(job.id, {"duration": 5}), (job.id, {"duration": 5})]


async def test_finished_provider_releases_slot_during_storage_retry(monkeypatch):
    job = SimpleNamespace(
        id="video-awaiting-storage",
        status="in_progress",
        provider_task_id="provider-accepted",
    )

    async def load(*_args):
        return job

    async def recover(_job, *, wake_inbox):
        assert not wake_inbox
        job.status = "transfer_failed"
        return False

    monkeypatch.setattr(h3_queue, "_load", load)
    monkeypatch.setattr(job_recovery, "_recover_job", recover)
    assert await h3_queue._poll(str(uuid4()), "workspace", job.id) == "transfer_pending"
