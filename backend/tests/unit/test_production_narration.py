import io
import wave
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from light import production_narration, production_voice
from light.mode import LightError
from light.production_narration import RATE, _voice_track, check_confirmation, fingerprint
from light.production_usage import tts_quote


pytestmark = pytest.mark.usefixtures("legacy_credit_denomination")


def _sample(seconds):
    out = io.BytesIO()
    with wave.open(out, "wb") as sound:
        sound.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        sound.writeframes(b"\x64\x00" * round(RATE * seconds))
    return out.getvalue()


def test_confirmed_voice_track_honors_the_edited_shots():
    shots = [{"start": 0, "end": 2}, {"start": 2, "end": 4}]
    audio, captions = _voice_track(shots, ["", "蔬菜入锅"], [b"", _sample(1.25)])
    assert captions == [{"from_sec": 2.12, "to_sec": 3.37, "text": "蔬菜入锅"}]
    with wave.open(io.BytesIO(audio)) as sound:
        assert sound.readframes(2 * RATE) == b"\x00\x00" * (2 * RATE)
        assert sound.getnframes() == 4 * RATE
    with pytest.raises(LightError) as error:
        _voice_track(shots, ["", "蔬菜入锅"], [b"", _sample(2)])
    assert error.value.code == "PRODUCTION_NARRATION_LENGTH"
    assert error.value.extra["shot"] == 2


def test_an_old_preview_cannot_replace_the_current_voice_or_footage():
    form = {"redo_narration": True, "asset_ids": ["original"], "voice_id": "system:documentary"}
    form["narration_draft"] = {"id": "cut", "materials": fingerprint(form)}
    form["narration_preview"] = {"id": "preview", "draft_id": "cut", "voice_id": form["voice_id"], "locale": "zh-CN"}
    check_confirmation(form, "preview", "zh-CN")
    for edit in (
        {"asset_ids": ["different"]},
        {"voice_id": "system:bright"},
        {"promotion_brief": {"offer": "晚间驻唱和咖啡"}},
        {"output_language": "越南语"},
        {"narration_preview": None},
    ):
        with pytest.raises(LightError) as error:
            check_confirmation({**form, **edit}, "preview", "zh-CN")
        assert error.value.code == "PRODUCTION_NARRATION_CONFIRM"
    with pytest.raises(LightError):
        check_confirmation(form, "preview", "en-US")
    check_confirmation({"redo_narration": False}, None, "en-US")


@pytest.mark.asyncio
@pytest.mark.parametrize(("output_language", "expected_locale"), [
    ("越南语", "vi-VN"), ("泰语", "th-TH"), ("ภาษาไทย", "th-TH"), ("巴西葡萄牙语", None),
])
async def test_narration_uses_the_saved_output_language(monkeypatch, output_language, expected_locale):
    form = {"redo_narration": True, "output_language": output_language, "shop": "", "template": "documentary"}
    monkeypatch.setattr(production_narration, "_snapshot", AsyncMock(return_value=(
        form, "test/model", [SimpleNamespace(id="source")],
    )))
    reads = AsyncMock(return_value=[{"duration": 4, "speech": "中文原声"}])
    monkeypatch.setattr(production_narration, "_read_all", reads)
    planner = AsyncMock(return_value={"shots": [
        {"source": 1, "start": 0, "end": 3, "label": "Món mới", "text": "Mời bạn thử."},
    ]})
    monkeypatch.setattr(production_narration, "_structured", planner)
    monkeypatch.setattr(production_narration, "_save", AsyncMock())
    monkeypatch.setattr(production_narration, "_draft_view", lambda draft, _: draft)
    request = production_narration.DraftRequest(revision=1, emphasis="强调招牌菜")
    if expected_locale:
        result = await production_narration.draft("user", "workspace", "draft", request, "zh-CN")
        assert result["locale"] == expected_locale
        assert planner.await_args.args[3] == expected_locale
    else:
        with pytest.raises(LightError, match="Replacement narration supports") as error:
            await production_narration.draft("user", "workspace", "draft", request, "zh-CN")
        assert error.value.code == "PRODUCTION_NARRATION_LANGUAGE"
        reads.assert_not_awaited()
        planner.assert_not_awaited()


async def test_thai_synthesis_uses_the_documented_voice_and_language_hint(monkeypatch):
    voice_request = AsyncMock(return_value={"output": {}})
    monkeypatch.setattr(production_voice, "_call", voice_request)
    model, voice = await production_voice.resolve("user", "system:documentary", "th-TH")
    assert voice == "qwen-audio-3.1-tts-flash-sailom_th"
    text = "จานละ 89 บาท"
    await production_voice._synthesize(model, voice, text, "th-TH")
    voice_request.assert_awaited_once_with("SpeechSynthesizer", model, {
        "text": text, "voice": voice, "format": "wav", "sample_rate": 24000, "language_hints": ["th"],
    }, receipt=True)



def test_bailian_speech_usage_uses_input_and_output_tokens():
    amount = tts_quote("qwen-audio-3.1-tts-flash", {"input_tokens": 16, "output_tokens": 39})
    assert amount.credits == amount.cost == Decimal("0.000492")


def test_streaming_voice_uses_actual_pcm_length():
    from light.production_voice import _canonical_wav

    valid = _sample(2.4)
    streaming = bytearray(valid)
    streaming[4:8] = (0x7FFFFFBF).to_bytes(4, "little")
    streaming[40:44] = (0x7FFFFF9B).to_bytes(4, "little")
    assert _canonical_wav(bytes(streaming)) == (valid, 2.4)
    assert _canonical_wav(valid)[0] is valid
