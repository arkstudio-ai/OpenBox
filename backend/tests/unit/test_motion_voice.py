from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from light import motion_voice, motion_workshop_media
from light.mode import LightError


@pytest.mark.parametrize(("container", "duration", "error"), [
    ("wav", "5.2", None), ("mp3", "5.2", "MOTION_WORKSHOP_VOICE_FORMAT"),
    ("wav", "40", "MOTION_WORKSHOP_VOICE_DURATION"), ("wav", "1.99", "MOTION_WORKSHOP_VOICE_DURATION"),
])
async def test_voice_probe_checks_bytes_format_and_duration(monkeypatch, container, duration, error):
    import json

    probe = AsyncMock(return_value=json.dumps({"streams": [{"codec_type": "audio"}],
                                             "format": {"format_name": container, "duration": duration}}))
    monkeypatch.setattr(motion_workshop_media, "_run", probe)
    if error:
        with pytest.raises(LightError) as raised:
            await motion_voice._audio_facts("encrypted-internal-url", "wav")
        assert raised.value.code == error
        assert "encrypted-internal-url" not in str(raised.value)
    else:
        assert (await motion_voice._audio_facts("encrypted-internal-url", "wav"))["duration_sec"] == 5.2


@pytest.mark.parametrize("mime,size", [("audio/ogg", 50), ("audio/mpeg", 15 * 1024**2 + 1)])
def test_voice_rejects_unsupported_files_before_probe(mime, size):
    with pytest.raises(LightError, match="15 MiB"):
        motion_voice.asset_format(SimpleNamespace(mime=mime, size=size))


@pytest.mark.parametrize("container", ["mp3", "mov"])
async def test_voice_media_may_include_cover_art_but_not_video(monkeypatch, container):
    import json

    stream = {"codec_type": "video", "disposition": {"attached_pic": 1}}
    facts = {"streams": [{"codec_type": "audio"}, stream], "format": {"format_name": container, "duration": 4}}
    probe = AsyncMock(side_effect=lambda *args, **kwargs: json.dumps(facts))
    monkeypatch.setattr(motion_workshop_media, "_run", probe)
    assert (await motion_voice._audio_facts("encrypted-internal-url", container))["duration_sec"] == 4
    stream["disposition"]["attached_pic"] = 0
    with pytest.raises(LightError) as exc:
        await motion_voice._audio_facts("encrypted-internal-url", container)
    assert exc.value.code == "MOTION_WORKSHOP_VOICE_FORMAT"
