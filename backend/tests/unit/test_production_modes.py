from types import SimpleNamespace

import pytest

from light import production_form as forms, video_language
from models.message import TextPart
from video import shot_review


def session(form):
    return SimpleNamespace(id="s", light_production=form, light_entry="video", is_deleted=False)


def test_language_is_frozen_for_render_and_overrides_reference_copy():
    form = forms.initial_form("video", "", "中文参考文案。")
    assert not form["perfect_film"]
    assert video_language.for_form(form, "vi-VN") == "vi"
    form["output_language"] = "巴西葡萄牙语"
    form["run"] = {"output_language": video_language.output_name(form, "en-US")}
    assert '巴西葡萄牙语' in video_language.task_direction(form, "vi-VN")
    assert "spoken_line" in video_language.task_direction(form)
    assert "字幕" in video_language.task_direction(form)


@pytest.mark.parametrize("perfect", [False, True])
def test_tool_access_and_background_worker_follow_confirmed_mode(perfect):
    form = forms.initial_form("video", "", "")
    form.update(builtin_h3=True, template_recipe={}, run={"action": "render",
                "job_prefix": "light:s:2", "perfect_film": perfect})
    task = session(form)
    tools = {name: SimpleNamespace(id=name) for name in (
        "video_generate", "video_compose", "video_analyze", "footage_analyze", "video_transcribe")}
    accessible = forms.restrict_guided_tools(tools, task, "render")
    assert {"video_generate", "video_compose", "video_transcribe"} <= accessible.keys()
    assert ("video_analyze" in accessible) is perfect
    assert ("footage_analyze" in accessible) is perfect
    assert bool(shot_review._group(task)) is perfect
    instruction = forms.turn_instruction(task, "render")
    assert ("跳过画面抽帧验收" in instruction) is not perfect
    assert ("仅修复不合格镜头" in instruction) is perfect
    recovery = TextPart(text="provider receipt", origin="system_recovery", origin_ref={
        "entrypoint": "light_video_resume", "job_prefix": "light:s:2"})
    assert forms.turn_action(task, SimpleNamespace(parts=[recovery])) == "render"
    recovery.origin_ref["job_prefix"] = "light:s:1"
    assert forms.turn_action(task, SimpleNamespace(parts=[recovery])) is None


@pytest.mark.parametrize("style", ["auto", "off"])
def test_video_copy_leaves_export_music_to_the_confirmed_setting(style):
    form = forms.initial_form("video", "", "")
    form.update(music_style=style, script="Silent source footage.", run={"music_style": style})
    prepare = forms.prepare_prompt("video", form)
    assert f"saved final background music setting is {style}" in prepare
    assert "do not promise a silent export" in prepare

    render = forms.render_prompt("video", form, "light:s:2", [])
    assert ("the App's explicit music setting still governs" in render) == (style == "auto")
    assert ("A complete single shot may be attached directly" in render) == (style == "off")

def test_freeform_photo_edit_can_go_directly_to_compose():
    form = forms.initial_form("video", "", "")
    form.update(script="仅使用原图裁切、推移。字幕：佳果以赠。", asset_ids=["asset_photo"],
                run={"video_model": "ComfyUI-MiniMax-H3", "target_duration": 15})
    instruction = forms.turn_instruction(session(form), "render")
    assert "original image asset directly in video_compose" in instruction
    assert "Skip generation, model lookup, H3 skill and per-shot validation" in instruction
    assert "Place each approved subtitle or title once" in instruction
    assert "Generate new footage only for shots that require new action" in instruction


def test_guided_cloud_parameters_reach_wire_and_budget_without_changing_other_routes():
    from agent.model.tool_payload import FrozenProviderTools, measure_tool_definitions
    from agent.tools.exposure import build_eligible_catalog
    from light.workflow import ProductionTurn
    from video.providers import jusuanhub
    from video.tools.production import video_generate_tool

    original = {"video_generate": video_generate_tool}
    message = SimpleNamespace(parts=[TextPart(text="render", origin="human", origin_ref={
        "entrypoint": "light_production", "action": "render"})])
    def projection(model, owner_input):
        row = session({"run": {"video_model": model, "video_resolution": "768p"}})
        turn = ProductionTurn(row, owner_input)
        tools = turn.tools(original)
        entry = build_eligible_catalog(tools).entries["video_generate"]
        wire = FrozenProviderTools.freeze(tools, "litellm").definitions("litellm")[0]["function"]
        assert entry.parameter_names == tuple(sorted(wire["parameters"]["properties"]))
        return wire["parameters"], entry.schema_digest, measure_tool_definitions(tools, "litellm").catalogue_wire_definition_chars

    full = projection("ComfyUI-MiniMax-H3", message)
    params, digest, size = projection(jusuanhub.MODEL, message)
    fields = params["properties"]
    assert not ({"h3_profile", "poster_motion_region", "seed", "model", "resolution", "generate_audio", "watermark"} & fields.keys())
    assert params["additionalProperties"] is False
    assert fields["ratio"]["enum"] == sorted(jusuanhub.RATIOS)
    assert (fields["duration"]["minimum"], fields["duration"]["maximum"]) == jusuanhub.DURATION
    assert fields["prompt"]["maxLength"] == jusuanhub.MAX_PROMPT
    assert "h3_profile" in full[0]["properties"] and size < full[2] and digest != full[1]
    assert projection(jusuanhub.MODEL, None) == projection("ComfyUI-MiniMax-H3", message) == full


async def test_guided_render_cannot_pay_for_an_unsolicited_second_cut():
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from light.workflow import ProductionTurn
    from video.tools.compose import video_compose_tool

    submit = AsyncMock()
    tool = replace(video_compose_tool, execute=submit)
    row = session({"run": {"job_prefix": "light:example:4"}})
    message = SimpleNamespace(parts=[TextPart(text="render", origin="human", origin_ref={
        "entrypoint": "light_production", "action": "render"})])
    direct = ProductionTurn(row, message).tools({"video_compose": tool})["video_compose"]
    key = "light:example:4:final"
    ctx = SimpleNamespace()
    refusal = await direct.execute({"action": "submit", "idempotency_key": key + ":no-music"}, ctx)
    assert refusal.metadata == {"error": True, "reason": "guided_final_key"}
    submit.assert_not_awaited()
    requested = {"action": "submit", "idempotency_key": key}
    await direct.execute(requested, ctx)
    submit.assert_awaited_once_with(requested, ctx)
