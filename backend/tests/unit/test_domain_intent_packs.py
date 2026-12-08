"""Plugin intent declarations route and budget every workspace's eligible tools."""
import pytest
from pydantic import BaseModel, Field

import core.config as config_mod
from agent.extensions import KernelExtensions, use
from agent.tools.intent_packs import (
    IntentPack, IntentPackTable, IntentToolPack, ResidentCandidate, registered_intent_packs,
)
from agent.tools.exposure import ExposureSignals, build_eligible_catalog, portable_plan, route_explicit_intent_packs
from agent.tools.exposure_budget import ExposureBudgets, apply_exposure_budget
from core.config import AgentTuningConfig, OpenBoxConfig
from tool.framework.tool import ToolInfo, ToolResult
from tests.unit.test_durable_questions import state  # noqa: F401


class _Args(BaseModel):
    query: str = Field(description="marker")


async def _execute(args, ctx):
    return ToolResult(title="ok", output="ok")


def _tool(tool_id: str, **kwargs) -> ToolInfo:
    return ToolInfo(id=tool_id, description=f"Use {tool_id}.", parameters=_Args, execute=_execute, **kwargs)


@pytest.mark.parametrize("text,expected", [
    ("17 加 25 等于多少", False), ("把上一条视频再发给我", True),
    ("上一份成品", True), ("Show that clip again", True), ("导出这份文件", True),
    ("请再发一次", True), ("帮我重发验证码", False),
])
def test_delivery_can_be_requested_after_the_final_card(text, expected):
    plan = portable_plan(build_eligible_catalog({name: _tool(name) for name in
        ("share_file", "image_to_pdf", "capability_search")}), agent_name="build",
        signals=ExposureSignals(user_task_text=text))
    assert ("share_file" in plan.direct_ids) is expected


def test_production_declarations_keep_the_pack_order_and_recovery_priority():
    table = registered_intent_packs()
    assert table.names == ("planning", "efficiency", "research", "browser", "vision", "delivery",
                           "automation", "image", "video_clip", "video", "skill_admin")
    assert table.precedence_order[:4] == ("video", "delivery", "browser", "planning")
    assert table.members("video")[:3] == ("video_generate", "share_file", "video_compose")


@pytest.mark.parametrize("signals,expected", [
    (ExposureSignals(user_task_text="修复这个 Python 函数"), ()),
    (ExposureSignals(user_task_text="只加载并总结 video-production skill，不要制作视频"), ()),
    (ExposureSignals(user_task_text="do not load a skill. Create a video"), ("video_clip",)),
    (ExposureSignals(user_task_text="解释一下视频编码是什么"), ()),
    (ExposureSignals(user_task_text="How does video editing work?"), ()),
    (ExposureSignals(user_task_text="把刚才的视频再发我"), ("delivery",)),
    (ExposureSignals(user_task_text="Please resend that video"), ("delivery",)),
    (ExposureSignals(user_task_text="Explain image compression"), ()),
    (ExposureSignals(user_task_text="Send that image again"), ("delivery",)),
    (ExposureSignals(user_task_text="What video models are available to me?"), ("video_clip",)),
    (ExposureSignals(user_task_text="现在有哪些可用的图片模型"), ("image",)),
    (ExposureSignals(user_task_text="帮我做一条15秒短视频"), ("video_clip",)),
    (ExposureSignals(user_task_text="先解释视频编码，再帮我做一个短视频"), ("video_clip",)),
    (ExposureSignals(user_task_text="帮我做个不要字幕的视频"), ("video_clip",)),
    (ExposureSignals(user_task_text="禁止生成视频"), ()),
    (ExposureSignals(user_task_text="刚才的视频为什么那么模糊？"), ()),
    (ExposureSignals(user_task_text="不要重发刚才的视频，只解释编码是什么"), ()),
    (ExposureSignals(user_task_text="不要把刚才的视频再发我"), ()),
    (ExposureSignals(user_task_text="Do not resend the video. Explain how encoding works."), ()),
    (ExposureSignals(user_task_text="重新生成刚才的视频"), ("video_clip",)),
    (ExposureSignals(user_task_text="帮我发一下刚才那条视频"), ("delivery",)),
    (ExposureSignals(user_task_text="给我做一个，15秒短视频"), ("video_clip",)),
    (ExposureSignals(user_task_text="重发这个视频", attachment_kinds=("video",)), ("delivery",)),
    (ExposureSignals(user_task_text="重发这张图片", attachment_kinds=("image",)), ("delivery",)),
    (ExposureSignals(user_task_text="Tạo video 15 giây về chú chó"), ("video_clip",)),
    (ExposureSignals(user_task_text="就这么剪"), ("video",)),
    (ExposureSignals(user_task_text="帮我做一个15秒多镜头小狗视频"), ("video",)),
    (ExposureSignals(user_task_text="Make a multi-shot video of a puppy"), ("video",)),
    (ExposureSignals(user_task_text="每天上午 9 点提醒我提交日报"), ("automation",)),
    (ExposureSignals(user_task_text="打开浏览器点击登录"), ("browser",)),
    (ExposureSignals(urls=("https://example.com/docs",)), ("research",)),
    (ExposureSignals(attachment_kinds=("image",)), ("image",)),
    (ExposureSignals(attachment_kinds=("VIDEO",)), ("video",)),
    (ExposureSignals(user_task_text="做一个口播视频，然后导出并创建一个技能"), ("delivery", "video", "skill_admin")),
    (ExposureSignals(user_task_text="plan the browser research and share file"), ("planning", "research", "browser", "delivery")),
])
def test_requests_match_the_declared_packs_in_order(signals, expected):
    assert route_explicit_intent_packs(signals) == expected


async def test_information_creation_and_redelivery_on_the_model_wire(state, monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from sqlalchemy import func, select

    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from tests.replay import harness

    asset_id = "asset_original_clip"
    async with get_db_session() as db:
        db.add(FileAsset(id=asset_id, user_id=harness.USER, workspace_id="w1", session_id=harness.SESSION,
                         name="original.mp4", mime="video/mp4", oss_key="owned/original", status="ready",
                         source="agent", size=16, created_at=datetime.now(timezone.utc)))

    monkeypatch.setattr(harness, "REAL_TOOLS", harness.REAL_TOOLS | {"share_file", "video_generate"})
    case = {"turns": [
        {"user": "解释一下视频编码是什么", "replies": [{"text": "视频编码是把画面压缩成可传输的数据。"}]},
        {"user": "帮我做一条15秒短视频", "replies": [
            {"tool_calls": [{"id": "models", "name": "video_generate", "arguments": {"action": "models"}}]},
            {"text": "请确认你想用的档位。"}]},
        {"user": "把刚才的视频再发我", "replies": [
            {"tool_calls": [{"id": "deliver", "name": "share_file", "arguments": {"asset_id": asset_id}}]},
            {"text": "已发送。"}]},
    ]}
    run = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first_tools = {}
    for req in run["requests"]:
        first_tools.setdefault(req["turn"], {tool["function"]["name"] for tool in req["body"]["tools"]})
    assert "video_generate" not in first_tools[1]
    assert "video_generate" in first_tools[2]
    assert "share_file" in first_tools[3] and "video_generate" not in first_tools[3]
    parts = [part for message in run["messages"] for part in message["parts"]]
    assert [part["tool"] for part in parts if part["type"] == "tool"] == ["video_generate", "share_file"]
    assert [part["asset_id"] for part in parts if part["type"] == "file"] == [asset_id]
    async with get_db_session() as db:
        assert await db.scalar(select(func.count()).select_from(VideoJob)) == 0


def _build_catalog(monkeypatch):
    from agent.agent import AGENTS
    from tool.framework import registry

    monkeypatch.setattr(registry, "_tools", {})
    registry.register_builtin_tools(load_custom=False)
    return build_eligible_catalog(registry.get_tools_for_agent(AGENTS["build"].tools))


@pytest.mark.parametrize("request_text", [
    "我现在是什么视频档位", "帮我生成小狗玩球的视频", "帮我做一个15秒竖屏小狗玩球视频",
    "Make a 15-second vertical video of a puppy", "Make a video of a puppy playing for 15 seconds",
])
def test_simple_video_turn_only_preloads_the_generation_control(monkeypatch, request_text):
    catalog = _build_catalog(monkeypatch)
    plan = portable_plan(catalog, agent_name="build", editor_id="edit",
                         signals=ExposureSignals(user_task_text=request_text))
    assert "video_generate" in plan.direct_ids
    assert {"video_compose", "video_analyze", "video_transcribe", "desktop_publish"} <= set(plan.discovery_ids)
    assert catalog.entries["question"].schema_chars <= ExposureBudgets().single_tool_soft_chars


@pytest.mark.parametrize("production, broad", [(False, False), (True, True)])
def test_standalone_clip_recovery_uses_only_its_control_unless_processing_a_production(monkeypatch, production, broad):
    catalog = _build_catalog(monkeypatch)
    signals = ExposureSignals(has_active_video_job=True, only_standalone_video_jobs=True,
                              has_active_video_production=production)
    plan = portable_plan(catalog, agent_name="build", signals=signals)
    assert "video_generate" in plan.direct_ids
    assert ("video_compose" in plan.direct_ids) is broad
    assert ("desktop_publish" in plan.direct_ids) is broad


def test_production_budget_keeps_the_lead_control_for_a_paid_job(monkeypatch):
    catalog = _build_catalog(monkeypatch)
    signals = ExposureSignals(user_task_text="每天提醒我继续制作15秒小狗视频", has_active_video_job=True)
    plan = portable_plan(catalog, agent_name="build", editor_id="edit", signals=signals)
    budget = apply_exposure_budget(catalog, plan)
    assert plan.reasons["cron"] == "intent:automation"
    assert plan.reasons["share_file"] == "product:video"
    assert budget.plan.reasons["video_generate"] == "product:video"


def _custom_registry(*packs):
    return KernelExtensions(tool_packs=tuple(packs))


def test_all_workspaces_use_installed_declarations_while_resident_promotion_stays_scoped(monkeypatch):
    tuning = AgentTuningConfig.model_validate({
        "domain_intent_packs": False, "resident_tool_promotion": True, "workspaces": ["internal"],
    })
    monkeypatch.setattr(config_mod, "_config", OpenBoxConfig(agent_tuning=tuning))
    pack = IntentPack("custom", ("cron",), when_requested=lambda request: "xyzzy" in request.text)
    plugin = IntentToolPack("workflow", pack, resident=(ResidentCandidate("web_search", 1),))
    catalog = build_eligible_catalog({name: _tool(name) for name in ("capability_search", "cron", "web_search")})
    with use(_custom_registry(plugin)):
        for workspace_id in ("internal", "customer", ""):
            signals = ExposureSignals(user_task_text="xyzzy", workspace_id=workspace_id)
            plan = portable_plan(catalog, agent_name="build", signals=signals)
            assert plan.reasons["cron"] == "intent:custom"
            assert plan.pack_table is registered_intent_packs()
            assert ("web_search" in plan.direct_ids) == (workspace_id == "internal")


def test_domain_table_preloads_only_platform_builtins():
    pack = IntentPack("mixed", ("cron", "custom_tool", "mcp_remote"), when_requested=lambda request: True)
    tools = {
        "cron": _tool("cron"),
        "custom_tool": _tool("custom_tool", source="custom"),
        "mcp_remote": _tool("mcp_remote", source="mcp", plane="sandbox"),
    }
    catalog = build_eligible_catalog(tools)
    with use(_custom_registry(IntentToolPack("mixed", pack))):
        plan = portable_plan(catalog, agent_name="build", signals=ExposureSignals(user_task_text="anything"))
    assert plan.reasons.get("cron") == "intent:mixed"
    assert "custom_tool" not in plan.direct_ids
    assert "mcp_remote" not in plan.direct_ids
    assert catalog.entries["mcp_remote"].pack is None


def test_product_state_pins_a_domain_pack():
    catalog = build_eligible_catalog({"video_generate": _tool("video_generate"), "share_file": _tool("share_file")})
    plan = portable_plan(catalog, agent_name="build", signals=ExposureSignals(has_active_video_job=True))
    assert plan.reasons["video_generate"] == "product:video"
    assert plan.reasons["share_file"] == "product:video"
    budget = apply_exposure_budget(catalog, plan)
    assert {"video_generate", "share_file"} <= set(budget.plan.direct_ids)


def test_without_registered_packs_tools_stay_discoverable():
    catalog = build_eligible_catalog({"cron": _tool("cron"), "capability_search": _tool("capability_search")})
    with use(KernelExtensions()):
        assert registered_intent_packs().packs == ()
        plan = portable_plan(catalog, agent_name="build", signals=ExposureSignals(user_task_text="每天提醒我"))
    assert "cron" in plan.deferred_ids
    assert plan.discovery_ids == ("cron",)


class _BrokenDeclaration(IntentToolPack):
    def intent_packs(self):
        raise RuntimeError("declaration failed")


def test_a_failing_declaration_or_trigger_preloads_nothing_of_its_own():
    def broken_trigger(request):
        raise ValueError("trigger failed")

    healthy = IntentPack("healthy", ("cron",), when_requested=lambda request: True)
    noisy = IntentPack("noisy", ("web_search",), when_requested=broken_trigger)
    with use(_custom_registry(_BrokenDeclaration("broken"), IntentToolPack("ok", healthy, noisy))):
        table = registered_intent_packs()
    assert table.names == ("healthy", "noisy")
    assert route_explicit_intent_packs(ExposureSignals(user_task_text="x"), table) == ("healthy",)


def test_budget_uses_the_plan_owners_ranking_after_the_registry_changes():
    early = IntentPack("early", ("a", "shared"), when_requested=lambda request: True, order=10)
    late = IntentPack("late", ("b", "shared"), when_requested=lambda request: True, order=20, precedence=0)
    catalog = build_eligible_catalog({name: _tool(name) for name in ("a", "b", "shared")})
    with use(_custom_registry(IntentToolPack("source", late, early))):
        plan = portable_plan(catalog, agent_name="build")
    assert plan.pack_table.names == ("early", "late")
    assert plan.pack_table.precedence_order == ("late", "early")
    assert plan.reasons["shared"] == "intent:late"

    limit = catalog.entries["b"].schema_chars
    with use(KernelExtensions()):
        result = apply_exposure_budget(catalog, plan, budgets=ExposureBudgets(
            visible_soft_chars=limit, visible_hard_chars=limit,
        ))
    assert result.plan.direct_ids == ("b",)
    assert result.plan.deferred_ids == ("a", "shared")


def test_duplicate_and_malformed_packs_are_rejected():
    with pytest.raises(ValueError):
        IntentPack("Bad Name", ("cron",))
    with pytest.raises(ValueError):
        IntentPack("empty", ())
    with pytest.raises(ValueError):
        IntentPack("twice", ("cron", "cron"))
    first = IntentPack("same", ("cron",))
    table = IntentPackTable.of([first, IntentPack("same", ("web_search",))])
    assert table.members("same") == ("cron",)


async def test_collected_signals_carry_the_workspace_for_resident_promotion(monkeypatch):
    from agent.tools import exposure_signals

    async def false(*args):
        return False

    async def no_assets(*args):
        return ()

    monkeypatch.setattr(exposure_signals, "_has_open_todos", false)
    monkeypatch.setattr(exposure_signals, "_has_video_state", false)
    monkeypatch.setattr(exposure_signals, "_deliverable_asset_ids", no_assets)
    signals = await exposure_signals.collect_exposure_signals(
        [], session_id="s1", user_id="u1", workspace_id="ws_internal")
    assert signals.workspace_id == "ws_internal"
    assert signals == ExposureSignals(workspace_id="ws_internal")
    assert (await exposure_signals.collect_exposure_signals([], session_id="s1", user_id="u1")).workspace_id == ""


def test_domain_tool_packs_add_no_tools_and_never_refuse():
    import asyncio

    from tool.catalogs.domain_packs import general_tool_packs

    for pack in general_tool_packs():
        assert pack.tools() == {}
        assert pack.admit({"x": 1}, user_id="u") == {"x": 1}
        assert asyncio.run(pack.before_call("cron", {}, None)) is None
