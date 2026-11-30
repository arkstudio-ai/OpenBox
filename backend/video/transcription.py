"""Provider configuration and execution for video and footage transcription."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

from video.providers.router import auth_header


_SPOKEN_PUNCT = re.compile(r"[\s。！？；：，、,.!?;:…·~—\-\"\'“”‘’（）()《》<>【】\[\]]+")
_SPOKEN_FILLERS = "嗯呃唔诶哦噢喔呀啊吧呢啦嘛"


def normalize_spoken_text(value: str) -> str:
    """What is audible: punctuation, fillers, letter case and Unicode form do not count (mirrors lint_prompt.py)."""
    import unicodedata
    compact = _SPOKEN_PUNCT.sub("", unicodedata.normalize("NFC", value or "")).casefold()
    return compact.translate({ord(char): None for char in _SPOKEN_FILLERS})


@dataclass(frozen=True)
class VideoTranscriptionTarget:
    engine: str
    model: str
    api_key: str
    base_url: str
    timeout_seconds: int
    poll_interval_seconds: float
    similarity_threshold: float


def configured_transcription_target() -> VideoTranscriptionTarget:
    from core.config import get_config

    settings = get_config().video_transcription
    engine = settings.engine.strip().lower()
    if engine not in {"dashscope", "openai_url"}:
        raise RuntimeError("video_transcription.engine must be dashscope or openai_url")
    base_url = settings.base_url.rstrip("/")
    if not base_url.startswith("http://") and not base_url.startswith("https://"):
        raise RuntimeError("video_transcription.base_url is not configured")
    if not settings.api_key:
        raise RuntimeError("video_transcription.api_key is not configured")
    if not settings.model:
        raise RuntimeError("video_transcription.model is not configured")
    return VideoTranscriptionTarget(
        engine=engine,
        model=settings.model,
        api_key=settings.api_key,
        base_url=base_url,
        timeout_seconds=settings.timeout_seconds,
        poll_interval_seconds=settings.poll_interval_seconds,
        similarity_threshold=settings.similarity_threshold,
    )


async def _dashscope_transcribe(
    target: VideoTranscriptionTarget, audio_url: str, language: str = "zh"
) -> dict[str, Any]:
    import httpx
    from trajectory.capture import capture_service_dispatch, capture_http_response, observe_service_response

    async with httpx.AsyncClient(timeout=target.timeout_seconds, follow_redirects=True) as client:
        payload = {"model": target.model, "input": {"file_urls": [audio_url]},
                   "parameters": {"channel_id": [0],
                                  **({"language_hints": [language]} if language != "auto" else {})}}
        async with capture_service_dispatch(purpose="audio_transcription", provider="dashscope",
                model=target.model, operation="POST /api/v1/services/audio/asr/transcription",
                body=payload, profile="audio_transcription") as capture:
            submitted = await client.post(
                f"{target.base_url}/api/v1/services/audio/asr/transcription",
                headers={"Authorization": auth_header(target), "Content-Type": "application/json",
                         "X-DashScope-Async": "enable"}, json=payload)
            submitted_data = await capture_http_response(capture, submitted)
            submitted.raise_for_status()
            task_id = str((submitted_data.get("output") or {}).get("task_id") or "")
            if not task_id:
                raise RuntimeError("DashScope transcription response did not include a task_id")

        deadline = asyncio.get_running_loop().time() + target.timeout_seconds
        finished: dict[str, Any] | None = None
        while asyncio.get_running_loop().time() < deadline:
            response = await client.get(
                f"{target.base_url}/api/v1/tasks/{task_id}",
                headers={"Authorization": auth_header(target)},
            )
            response.raise_for_status()
            data = response.json()
            await observe_service_response(data, operation="transcription_status")
            state = str((data.get("output") or {}).get("task_status") or "").upper()
            if state in {"SUCCEEDED", "FAILED", "CANCELED", "UNKNOWN"}:
                finished = data
                break
            await asyncio.sleep(target.poll_interval_seconds)
        if finished is None:
            raise RuntimeError("DashScope transcription timed out")

        output = finished.get("output") or {}
        results = output.get("results") or []
        result = results[0] if results and isinstance(results[0], dict) else {}
        state = str(output.get("task_status") or "").upper()
        subtask_state = str(result.get("subtask_status") or "").upper()
        code = str(result.get("code") or output.get("code") or "")
        if state != "SUCCEEDED" or subtask_state not in {"", "SUCCEEDED"}:
            if "HAVE_NO_WORDS" in code.upper():
                return {
                    "text": "",
                    "duration_ms": None,
                    "model": target.model,
                    "provider": "dashscope",
                }
            detail = str(result.get("message") or output.get("message") or code or state)
            raise RuntimeError(f"DashScope transcription failed: {detail[:300]}")
        result_url = str(result.get("transcription_url") or "")
        if not result_url.startswith("https://"):
            raise RuntimeError("DashScope transcription completed without a result URL")
        downloaded = await client.get(result_url)
        downloaded.raise_for_status()
        transcript_data = downloaded.json()
        await observe_service_response(transcript_data, operation="transcription_result")

    transcripts = transcript_data.get("transcripts") or []
    text = "\n".join(
        str(item.get("text") or "").strip()
        for item in transcripts
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ).strip()
    duration_ms = (transcript_data.get("properties") or {}).get(
        "original_duration_in_milliseconds"
    )
    sentences = [
        {"from_sec": round(float(item.get("begin_time") or 0) / 1000, 2),
         "to_sec": round(float(item.get("end_time") or 0) / 1000, 2),
         "text": str(item.get("text") or "").strip()}
        for transcript in transcripts if isinstance(transcript, dict)
        for item in (transcript.get("sentences") or []) if isinstance(item, dict) and item.get("text")
    ]
    result = {
        "text": text,
        "duration_ms": duration_ms,
        "model": target.model,
        "provider": "dashscope",
    }
    words = [{"text": str(w["text"]), "from_sec": w["begin_time"] / 1000, "to_sec": w["end_time"] / 1000}
             for t in transcripts if isinstance(t, dict) for sentence in (t.get("sentences") or [])
             if isinstance(sentence, dict) for w in (sentence.get("words") or []) if isinstance(w, dict)
             and w.get("text") and isinstance(w.get("begin_time"), (int, float))
             and isinstance(w.get("end_time"), (int, float)) and w["end_time"] > w["begin_time"] >= 0]
    if words:
        result["words"] = words
    if sentences:
        # Sentence timings (footage_analyze cuts on them); absent when the
        # engine reports none, so the plain result keeps its shape.
        result["sentences"] = sentences
    return result


async def provider_transcribe(target: VideoTranscriptionTarget, audio_url: str,
                              language: str = "zh") -> dict[str, Any]:
    if target.engine == "dashscope":
        return await _dashscope_transcribe(target, audio_url, language)

    import httpx
    from trajectory.capture import capture_service_dispatch, capture_http_response

    payload = {"model": target.model, "audio_url": audio_url, "response_format": "json"}
    async with capture_service_dispatch(purpose="audio_transcription", provider="openai_url",
            model=target.model, operation="POST /v1/audio/transcriptions", body=payload,
            profile="audio_transcription", accepted=False) as capture:
        async with httpx.AsyncClient(timeout=target.timeout_seconds, follow_redirects=True) as client:
            response = await client.post(f"{target.base_url}/v1/audio/transcriptions",
                headers={"Authorization": auth_header(target), "Content-Type": "application/json"},
                json=payload)
        data = await capture_http_response(capture, response)
        response.raise_for_status()
        text = str(data.get("text") or "").strip()
        if not text:
            raise RuntimeError("transcription returned no spoken text")
        return {"text": text, "duration_ms": data.get("duration_ms") or data.get("durationMs"),
                "model": target.model, "provider": "openai_url"}
