"""The model-readable lines of a video job receipt (video.tools.receipts.job_lines)."""
from types import SimpleNamespace

from video.tools.receipts import job_lines


def _job(kind="segment", **request):
    return SimpleNamespace(id="j1", status="running", kind=kind, request_data=request, result_data=None,
                           production_id=None, segment_id=None, provider_task_id=None, sandbox_job_id=None,
                           error=None)


def test_a_segment_receipt_names_the_reference_roles_the_provider_received():
    assert "reference_roles=character,scene" in job_lines(_job(roles=["character", "scene", 3]))
    assert "reference_roles=none" in job_lines(_job(roles=[]))
    assert not any(line.startswith("reference_roles=") for line in job_lines(_job()))
    assert not any(line.startswith("reference_roles=") for line in job_lines(_job("compose", roles=["scene"])))


def test_a_background_review_receipt_says_await_ready_returns_the_review():
    assert "background_review=true; await_ready returns the picture, speech and timings." in job_lines(
        _job(background_review=True))
