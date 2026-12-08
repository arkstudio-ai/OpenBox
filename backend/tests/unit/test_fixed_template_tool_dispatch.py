"""Reproduce the 60-second production trace through tool admission and H3 submit."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace

import httpx

from agent.exposure_signals import collect_exposure_signals
from agent.tool_exposure import ExposureSignals
from agent.tool_runtime import assemble_tool_runtime
from core.config import OpenBoxConfig
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.file_asset import FileAsset
from db.models.message import Message
from db.models.session import Session
from db.models.video_job import VideoJob
from light import fixed_template, production_form
from models.message import TextPart
from tool import video_jusuanhub, video_production
from tool.capability_search import capability_search_tool
from tool.light_production_form import light_production_form_tool
from tool.video_compose import video_compose_tool
from tests.unit.test_video_submit_regression import new_context


CUTS = [(0.0, 12.8), (12.8, 23.56), (23.56, 35.76), (35.76, 47.96), (47.96, 60.0)]
TOOLS = {tool.id: tool for tool in (capability_search_tool, light_production_form_tool,
                                   video_production.video_generate_tool, video_compose_tool)}


async def test_confirmed_sixty_second_video_exposes_the_first_cut_and_accepts_h3_submission(monkeypatch):
    ctx = await new_context()
    ctx.guided_video_render = True
    ctx.production_target_duration = 60
    shot_steps = [[f"take-{n}"] for n in range(1, 6)]
    steps = {keys[0]: {"op": "video_generate"} for keys in shot_steps}
    steps["portrait"] = {"op": "image_generate"}
    steps["take-1"]["inputs"] = [{"step": "portrait", "role": "reference_image"}]
    steps["edit"] = {"op": "compose", "shots": [{"step": keys[0]} for keys in shot_steps]}
    workflow = {"root": "edit", "steps": steps, "shot_steps": shot_steps}
    form = production_form.initial_form("video", "Fixture", "Spoken advertisement")
    form["media_template"] = {"recipe": "Five spoken cuts", "workflow": workflow}
    prefix = f"light:{ctx.session_id}:7"
    form["run"] = {
        "action": "render", "id": f"inbox-{ctx.session_id}", "job_prefix": prefix,
        "copy_fit": "pending", "perfect_film": False,
        "template_video_spec": {"mode": "remake", "duration_sec": 60, "aspect_ratio": "384:683", "shot_spans": CUTS},
    }
    ctx.production_video_spec = form["run"]["template_video_spec"]
    ctx.production_template_workflow = workflow
    frame_id = f"frame-{ctx.session_id}"
    message_id = f"message-{ctx.session_id}"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id, project_id=ctx.project_id,
                       status="idle", agent="build", light_entry="video", light_production=form,
                       video_model=video_jusuanhub.MODEL, video_resolution="768p", created_at=now, updated_at=now))
        await db.flush()
        db.add(Message(id=message_id, user_id=ctx.user_id, session_id=ctx.session_id, role="user", created_at=now))
        await db.flush()
        db.add(AgentInboxItem(id=form["run"]["id"], user_id=ctx.user_id, session_id=ctx.session_id,
                              project_id=ctx.project_id, state="claimed", run_id=ctx.run_id, generation=1,
                              message_id=message_id, turn_id="turn-1", step_id="step-1", claim_token="claim-1",
                              claim_owner="test", claimed_at=now, claim_expires_at=now + timedelta(minutes=1),
                              prompt="开始生成视频。", attachments=[], delivery="followup", target="next-turn",
                              request_digest=sha256(b"fixture").hexdigest(), accepted_at=now, created_at=now, updated_at=now))
        db.add(FileAsset(id=frame_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                         session_id=ctx.session_id, project_id=ctx.project_id, status="ready", source="agent",
                         mime="image/jpeg", name="portrait.jpg", oss_key=f"assets/{ctx.user_id}/portrait.jpg",
                         size=1024, created_at=now))

    config = OpenBoxConfig(
        provider={"jusuanhub": {"api_key": "test-only", "base_url": "https://h3.invalid"}},
        video_generation={"model": video_jusuanhub.MODEL, "default_duration": 5, "default_ratio": "9:16",
                          "default_generate_audio": True, "default_watermark": False, "dedupe": False,
                          "models": [{"id": video_jusuanhub.MODEL, "channel": "jusuanhub", "provider": "jusuanhub",
                                      "resolutions": ["768p"], "duration_range": [5, 15]}]},
    )
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr("core.oss.get_oss", lambda: SimpleNamespace(
        presign_get=lambda key, **_: f"https://frames.invalid/{key}",
    ))
    monkeypatch.setattr("tool.video_production.video_ready.watch", lambda _job: None)
    shots = []

    def provider(request):
        assert request.url.host == "h3.invalid"
        assert request.url.path == "/v2/video_generation"
        shots.append((request.headers["Idempotency-Key"], json.loads(request.content)))
        return httpx.Response(202, json={"task_id": "accepted-cut-one"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(provider), **kw))

    session = SimpleNamespace(id=ctx.session_id, user_id=ctx.user_id, light_entry="video", light_production=form)
    message = SimpleNamespace(parts=[TextPart(text="开始生成视频。", origin="human",
                                              origin_ref={"entrypoint": "light_production", "action": "render"})])
    action = production_form.turn_action(session, message)
    assert action == "render"
    signals = await collect_exposure_signals(message, session_id=ctx.session_id, user_id=ctx.user_id)
    assert not signals.has_active_video_production and not signals.has_active_video_job
    pending = assemble_tool_runtime(production_form.restrict_guided_tools(TOOLS, session, action), mode="portable",
                                    agent_name="build", signals=signals, exposure_config=config.tool_exposure)
    assert set(pending.provider_tools) == {"light_production_form"}
    checked = await pending.provider_tools["light_production_form"].execute({
        "action": "check_copy", "revision": form["revision"], "changes": {},
        "spoken_windows": [{"start": start, "end": end, "line": "这就是我想和大家分享的故事。"} for start, end in CUTS],
    }, ctx)
    assert checked.title == "Template copy checked", checked.output
    assert await production_form.refresh_copy_check(session, action) is False
    template = fixed_template.for_form(session.light_production)
    ctx.fixed_video_template = template
    stage = await fixed_template.tool_stage(template, user_id=ctx.user_id, session_id=ctx.session_id)
    assert stage == "generate"
    filming = assemble_tool_runtime(production_form.restrict_guided_tools(TOOLS, session, action, fixed_stage=stage),
                                    mode="portable", agent_name="build", exposure_config=config.tool_exposure,
                                    signals=replace(signals, required_tool_ids=frozenset({"video_generate"})))
    assert filming.provider_plan.reasons["video_generate"] == "required"
    assert "video_compose" not in filming.eligible_catalog.entries
    result = await filming.provider_tools["video_generate"].execute({
        "action": "submit", "template_slot": "cut-1", "prompt": "A shop owner speaks naturally.",
        "spoken_line": "这就是我想和大家分享的故事。", "duration": 12,
        "input_assets": [{"asset_id": frame_id, "role": "reference_image"}],
    }, ctx)
    assert result.metadata.get("status") == "in_progress", result.output
    job_id = result.metadata["job_id"]
    assert len(shots) == 1
    provider_key, payload = shots[0]
    assert provider_key == job_id
    assert (payload["duration"], payload["resolution"], payload["ratio"]) == (13, "768P", "9:16")
    assert payload["content"][1]["role"] == "reference_image"
    async with get_db_session() as db:
        first = await db.get(VideoJob, job_id)
        assert (first.idempotency_key, first.provider_task_id) == (f"{prefix}:shot1", "accepted-cut-one")
        first.status = "completed"
        first.output_asset_id = frame_id
        for ordinal in range(2, 6):
            db.add(VideoJob(id=f"shot-{ordinal}-{ctx.session_id}", user_id=ctx.user_id, session_id=ctx.session_id,
                            kind="segment", idempotency_key=template.shot_key(ordinal), status="completed",
                            output_asset_id=frame_id, created_at=now, updated_at=now))

    stage = await fixed_template.tool_stage(template, user_id=ctx.user_id, session_id=ctx.session_id)
    assert stage == "compose"
    composing = assemble_tool_runtime(production_form.restrict_guided_tools(TOOLS, session, action, fixed_stage=stage),
                                      mode="portable", agent_name="build", exposure_config=config.tool_exposure,
                                      signals=ExposureSignals(required_tool_ids=frozenset({"video_compose"})))
    assert composing.provider_plan.reasons["video_compose"] == "required"
    assert "video_compose" in composing.step_executable_ids


def test_ordinary_video_generation_stays_below_the_portable_discovery_limit():
    config = OpenBoxConfig().tool_exposure
    runtime = assemble_tool_runtime(TOOLS, mode="portable", agent_name="build", exposure_config=config,
                                    requested_ids={"video_generate"})
    for name in ("video_generate", "video_compose"):
        assert runtime.eligible_catalog.entries[name].schema_chars < config.single_tool_hard_chars
    assert "video_generate" in runtime.step_executable_ids
