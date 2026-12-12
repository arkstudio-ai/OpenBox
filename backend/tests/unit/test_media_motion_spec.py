import json

import pytest
from pydantic import ValidationError

from light.media_motion_spec import MotionSpec
from light.media_templates import Draft
from light.media_video_spec import retime
from light.motion_recommend import MotionFilters


@pytest.fixture
def motion_data():
    return {
        "segments": [{"whitebox_key": "media-templates/motion/seed/whitebox.mp4", "duration_sec": 15,
                      "aspect_ratio": "16:9", "action": "追赶到街尾", "speech": [
                          {"from_sec": 3, "to_sec": 12, "speaker": "主角", "chars": 55},
                      ]}],
        "skeleton": [{"key": "pursuers", "fact": "一群人追主角"},
                     {"key": "speech", "fact": "主角独白", "max_chars": 55}],
        "core": "带着宝贝被一群人追",
        "samples": [{"output_key": "media-templates/motion/seed/sample.mp4", "model": "Metaso-MiniMax-H3",
                     "prompt": "店员边跑边喊", "mapping": {"pursuers": "顾客", "speech": "今天最后一杯"}}],
        "source": {"original_key": "media-templates/motion/seed/source.mp4", "whitebox_prompt": "转白模的原始提示词"},
    }


@pytest.mark.parametrize("change", [
    lambda data: data["segments"].clear(),
    lambda data: data["segments"].append(data["segments"][0]),
    lambda data: data["segments"][0].update(duration_sec=16),
    lambda data: data["segments"][0].update(duration_sec=3),
    lambda data: data["segments"][0].update(aspect_ratio="8:1"),
    lambda data: data["segments"][0]["speech"][0].update(to_sec=16),
    lambda data: data["segments"][0].update(whitebox_key="assets/merchant/upload.mp4"),
    lambda data: data["segments"][0].update(whitebox_key="media-templates/motion/../private.mp4"),
    lambda data: data["skeleton"].clear(),
    lambda data: data["skeleton"].append(data["skeleton"][0]),
    lambda data: data["samples"].clear(),
    lambda data: data["samples"][0].update(model="JusuanHub-MiniMax-H3"),
    lambda data: data["samples"][0]["mapping"].pop("speech"),
    lambda data: data["samples"][0].update(output_key=data["source"]["original_key"]),
    lambda data: data["samples"][0].update(prompt=data["source"]["whitebox_prompt"]),
])
def test_motion_spec_rejects_invalid_editions(motion_data, change):
    change(motion_data)
    with pytest.raises(ValidationError):
        MotionSpec.model_validate(motion_data)


def test_motion_projection_retains_only_adaptation_data(motion_data):
    spec = MotionSpec.model_validate(motion_data)
    public = spec.public_spec()
    encoded = json.dumps(public, ensure_ascii=False)
    assert "media-templates/motion/" not in encoded and "转白模的原始提示词" not in encoded
    assert public["samples"][0] == {
        "prompt": "店员边跑边喊", "mapping": {"pursuers": "顾客", "speech": "今天最后一杯"}, "model": "Metaso-MiniMax-H3",
    }
    video = spec.video_spec()
    assert video["mode"] == "motion" and video["shot_spans"] == [[0, 15]]
    assert retime(video, 8) == video


def test_workshop_image_sources_remain_private_on_sample_versions(motion_data):
    sources = {"hero_image": "uploaded", "product_image": "generated", "future_reference": "generated"}
    motion_data["samples"][0]["workshop_image_sources"] = sources
    spec = MotionSpec.model_validate(motion_data)

    archived = spec.model_dump(mode="json")
    assert archived["samples"][0]["workshop_image_sources"] == sources
    assert MotionSpec.model_validate(archived).samples[0].workshop_image_sources == sources
    assert "workshop_image_sources" not in spec.public_spec()["samples"][0]


def test_motion_cannot_be_authored_as_a_merchant_draft(motion_data):
    spec = MotionSpec.model_validate(motion_data)
    with pytest.raises(ValidationError, match="platform-owned reference"):
        Draft(entry_id="video", asset_id="preview", title="动作参考模板", recipe="adapt the action using the approved materials",
              video_spec=spec.video_spec())


@pytest.mark.parametrize(("constraints", "matches"), [
    ({"aspect_ratio": "16:9", "duration_sec": 15, "has_dialogue": True, "handheld_shape": "long",
      "hero_image": "required", "product_image": "optional", "tags": ["chase", "怪谈"]}, True),
    ({"aspect_ratio": "9:16"}, False),
    ({"duration_sec": 14}, False),
    ({"has_dialogue": False}, False),
    ({"hero_image": "optional"}, False),
    ({"product_image": "required"}, False),
    ({"handheld_shape": "compact"}, False),
    ({"tags": ["chase", "missing"]}, False),
])
def test_motion_filters_apply_all_constraints(motion_data, constraints, matches):
    motion = MotionSpec.model_validate({**motion_data, "handheld_shape": "long", "needs": {"hero_image": "required"}})
    assert MotionFilters(**constraints).matches(motion, ["ＣＨＡＳＥ", "怪谈"]) is matches


def test_old_motion_shapes_remain_unknown(motion_data):
    motion = MotionSpec.model_validate(motion_data)
    assert "handheld_shape" not in motion.model_dump(exclude_none=False)
    assert MotionFilters().matches(motion, [])
    assert not MotionFilters(handheld_shape="none").matches(motion, [])
    assert not MotionFilters(handheld_shape="long").matches(motion, [])


def test_voice_reference_archive_is_never_in_merchant_spec(motion_data):
    voice = {"key": "media-templates/motion/seed/voice.wav", "mime": "audio/wav", "duration_sec": 5}
    spec = MotionSpec.model_validate({**motion_data, "voice_reference": voice})
    assert spec.model_dump(mode="json")["voice_reference"] == voice
    assert "voice_reference" not in spec.public_spec()
    assert voice["key"] not in json.dumps(spec.video_spec())
    with pytest.raises(ValidationError):
        MotionSpec.model_validate({**motion_data, "voice_reference": {**voice, "duration_sec": 15.01}})
