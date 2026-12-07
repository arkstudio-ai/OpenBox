"""Classify a usage event independently of the balance it currently debits."""

from typing import Literal

Meter = Literal["video", "gpt"]
VIDEO: Literal["video"] = "video"
GPT: Literal["gpt"] = "gpt"

_USAGE_METERS: dict[str, Meter] = {
    "chat": GPT,
    "title": GPT,
    "suggestions": GPT,
    "compaction": GPT,
    "compaction_chunk": GPT,
    "bash_judge": GPT,
    "cron_summary": GPT,
    "video_analyze": GPT,
    "narration_script": GPT,
    "hot_trends": GPT,
    "asset_description": VIDEO,
    "example_card": VIDEO,
    "footage_analyze": VIDEO,
    "video_generate": VIDEO,
    "video_compose": VIDEO,
    "image_gen": VIDEO,
    "video_transcribe": VIDEO,
    "voice_call": VIDEO,
    "voice_synthesis": VIDEO,
}


def meter_for_usage(kind: str, *, partner: bool = False) -> Meter:
    try:
        meter = _USAGE_METERS[kind]
    except KeyError:
        raise ValueError(f"No billing meter configured for usage kind {kind!r}") from None
    # Public /v1 accounts continue to use their existing credit contract.
    return VIDEO if partner else meter
