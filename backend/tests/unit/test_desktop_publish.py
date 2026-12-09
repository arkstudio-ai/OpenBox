"""desktop_publish: mode switch, budget, breaker, degrade path, job records, script builder."""
import uuid
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

import publish.desktop_policy as policy
import publish.desktop_service as svc
from publish import desktop_script as script
from publish.desktop_service import run_script_on_desktop as real_run_script_on_desktop
from publish.desktop_tool import DesktopPublishArgs, execute
from tool.framework.tool import ToolContext

SH = policy.SHANGHAI


@pytest.mark.parametrize("items,expected,identity", [
    ([{"aweme_id": "new", "item_title": "Shop launch", "create_time": 105}], {}, "new"),
    ([{"aweme_id": "old", "item_title": "Shop launch", "create_time": 90},
      {"aweme_id": "new", "item_title": "Shop launch", "create_time": 105}], {}, "new"),
    ([{"aweme_id": "other", "item_title": "Shop launch preview", "desc": "Shop launch", "create_time": 105}], {}, None),
    ([{"aweme_id": "other", "desc": "Shop launch preview", "create_time": 105}], {}, None),
    ([{"aweme_id": "one", "item_title": "Shop launch", "create_time": 105},
      {"aweme_id": "two", "item_title": "Shop launch", "create_time": 106}], {}, None),
    ([{"aweme_id": "one", "item_title": "Shop launch", "create_time": 105},
      {"aweme_id": "two", "item_title": "Shop launch", "create_time": 106}], {"item_id": "one"}, "one"),
    ([{"aweme_id": "other", "item_title": "Shop launch", "create_time": 105}], {"item_id": "original"}, None),
    ([{"aweme_id": "later", "item_title": "Shop launch", "create_time": 200}], {}, None),
    ([None, {"aweme_id": "no-time", "item_title": "Shop launch"}], {}, None),
])
def test_receipt_selection_rejects_stale_similar_ambiguous_and_other_items(items, expected, identity):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed to execute the desktop's JavaScript receipt selector")
    program = ("const data=JSON.parse(require('fs').readFileSync(0,'utf8')); const pick="
               + script.RECEIPT_SELECTOR + "; const hit=pick(data.items,data.expected); "
               "console.log(JSON.stringify(hit ? String(hit.aweme_id) : null));")
    result = subprocess.run([node, "-e", program], input=json.dumps({"items": items,
        "expected": {"title": "Shop launch", "created_after": 100, "created_before": 110, **expected}}),
        text=True, capture_output=True, timeout=5, check=True)
    assert json.loads(result.stdout) == identity


@pytest.fixture
def publish_transport(world, monkeypatch):
    """Keep the production script runner and result classifier in the test."""
    import json
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    class Client:
        @asynccontextmanager
        async def desktop_lease(self, **kwargs):
            yield

        async def execute(self, command, **kwargs):
            world["runs"].append(command)
            prefix = "OBX_RESULT " if command.startswith(": obx-desktop-publish;") else ""
            return SimpleNamespace(exit_code=world.get("exit_code", 0),
                                   stdout=prefix + json.dumps(world["result"]), stderr="")

    monkeypatch.setattr("platforms.desktop.service._client_for", lambda record: Client())
    monkeypatch.setattr(svc, "run_script_on_desktop", real_run_script_on_desktop)
    return world


@pytest.mark.parametrize("simulated", [False, True])
async def test_transport_preserves_risk_for_breaker_and_notification(publish_transport, simulated):
    from db.base import get_db_session
    from db.models.notification import Notification
    from db.models.platform_account import PlatformAccount
    from sqlalchemy import select

    w = publish_transport
    w["result"] = {"ok": False, "step": "evidence", "risk": "验证码",
                   "error": "risk signal (simulated): 验证码" if simulated else "risk signal: 验证码"}
    args = DesktopPublishArgs(action="publish", asset_id=w["aid"], title="演练", dry_run=True, simulate_risk=simulated)
    result = await execute(args, _ctx(w))
    assert result.metadata["degrade"] is True and result.metadata["retryable"] is False, result.output
    async with get_db_session() as db:
        account = await db.get(PlatformAccount, w["acct"])
        assert account.auto_publish_disabled_at is not None
        assert ("演练" in account.auto_publish_disabled_reason) is simulated
        notes = (await db.execute(select(Notification.kind).where(Notification.workspace_id == w["ws"]))).scalars().all()
        assert notes == ["desktop_publish_degraded"]
    again = await execute(args, _ctx(w))
    assert again.metadata["degrade"] is True and len(w["runs"]) == 1


async def test_transport_preserves_confirmed_login_expiry(publish_transport):
    w = publish_transport
    w["result"] = {"ok": False, "step": "goto", "login_expired": True, "error": "not logged in"}
    result = await execute(DesktopPublishArgs(action="publish", asset_id=w["aid"], title="演练", dry_run=True), _ctx(w))
    assert result.metadata["login_expired"] is True and result.metadata["retryable"] is False, result.output
    assert (await svc.creator_account(w["ws"])).status == "expired"


@pytest.mark.parametrize("step,retryable", [("upload", True), ("readback", False)])
async def test_transport_preserves_failed_step_to_avoid_duplicate_publish(publish_transport, step, retryable):
    w = publish_transport
    w["result"] = {"ok": False, "step": step, "error": "page operation timed out"}
    result = await execute(DesktopPublishArgs(action="publish", asset_id=w["aid"], title="测试"), _ctx(w))
    assert result.metadata["retryable"] is retryable
    assert result.metadata["degrade"] is False
    if not retryable:
        assert "发布结果不明" in result.output


async def test_transport_failure_and_login_probe_errors_still_raise(publish_transport):
    from platforms.desktop import service as desktop

    w = publish_transport
    w["result"] = {"error": "CDP unavailable"}
    with pytest.raises(desktop.BrowserNotRunning, match="CDP unavailable"):
        await desktop.run_on_desktop({"desktop_id": "ecd-test"}, {"action": "probe", "sites": []}, lease=True)
    w["exit_code"] = 7
    result = await execute(DesktopPublishArgs(action="publish", asset_id=w["aid"], title="演练", dry_run=True), _ctx(w))
    assert result.metadata["retryable"] is False and result.metadata["degrade"] is False
    assert "DesktopExecutionError" in result.output and "exit 7" in result.output


def _now_sh(hour: int) -> datetime:
    return datetime(2026, 9, 10, hour, 30, tzinfo=SH).astimezone(timezone.utc)


# ── pure policy ─────────────────────────────────────────────────────────────
def test_mode_resolution_breaker_wins_then_request_then_default():
    from types import SimpleNamespace as NS
    assert policy.resolve_mode(None, None, "auto")[0] == "auto"
    assert policy.resolve_mode(None, None, "package")[0] == "package"
    assert policy.resolve_mode("package", NS(auto_publish_disabled_at=None), "auto")[0] == "package"
    assert policy.resolve_mode("auto", NS(auto_publish_disabled_at=None), "package")[0] == "auto"
    mode, reason = policy.resolve_mode("auto", NS(auto_publish_disabled_at=datetime.now(timezone.utc), auto_publish_disabled_reason="风控信号「验证码」"), "auto")
    assert mode == "package" and "验证码" in reason
    # The person's own choice (设置 → 视频发布) beats template/request and deployment default, not the breaker.
    mode, reason = policy.resolve_mode("auto", NS(auto_publish_disabled_at=None), "auto", user_mode="package")
    assert mode == "package" and "抖音开放平台 API" in reason
    mode, reason = policy.resolve_mode("package", None, "package", user_mode="auto")
    assert mode == "auto" and "创作者后台" in reason
    assert policy.resolve_mode("package", None, "auto", user_mode=None)[0] == "package"
    mode, _ = policy.resolve_mode("auto", NS(auto_publish_disabled_at=datetime.now(timezone.utc), auto_publish_disabled_reason=None), "auto", user_mode="auto")
    assert mode == "package"


async def test_user_publish_route_setting_drives_precheck_and_api(world):
    """设置 → 视频发布: a stored per-user route decides the precheck, and the
    REST surface reports/clears it. Values are user-facing ('desktop'/'api'),
    never the internal mode names."""
    from api.publish_route import PreferenceUpdate, get_preference, set_preference
    from publish import route_pref

    ctx = _ctx(world)
    user = {"user_id": world["uid"], "workspace_id": world["ws"]}
    status = await get_preference(current_user=user)
    assert status["preference"] is None and status["deploymentDefault"] == "desktop" and status["effective"] == "desktop"

    status = await set_preference(PreferenceUpdate(route="api"), current_user=user)
    assert status["preference"] == "api" and status["effective"] == "api"
    r = await execute(DesktopPublishArgs(action="precheck", mode="auto"), ctx)
    assert r.metadata["mode"] == "package" and "按用户设置" in r.output and "douyin_publish" in r.output
    # publish refuses with degrade (→ QR package) before touching the desktop
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题", mode="auto"), ctx)
    assert r.metadata["degrade"] is True and world["runs"] == []

    status = await set_preference(PreferenceUpdate(route="desktop"), current_user=user)
    assert status["preference"] == "desktop"
    r = await execute(DesktopPublishArgs(action="precheck", mode="package"), ctx)
    assert r.metadata["mode"] == "auto" and "创作者后台" in r.output

    bad = await set_preference(PreferenceUpdate(route="auto"), current_user=user)
    assert bad.status_code == 400
    assert await route_pref.get_publish_route(world["uid"]) == "desktop"
    # Other keys in the shared `extra` bag survive.
    from db.repository.preference_repo import PgPreferenceRepo
    prefs = await PgPreferenceRepo().get(world["uid"])
    assert prefs["extra"]["publish_route"] == "desktop"

    status = await set_preference(PreferenceUpdate(route=None), current_user=user)
    assert status["preference"] is None and status["effective"] == "desktop"
    r = await execute(DesktopPublishArgs(action="precheck", mode="package"), ctx)
    assert r.metadata["mode"] == "package" and "按模版/参数指定" in r.output


def test_window_and_risk_patterns():
    assert policy.in_window(_now_sh(9), 8, 23) and not policy.in_window(_now_sh(23), 8, 23) and not policy.in_window(_now_sh(7), 8, 23)
    nxt = policy.next_window_start(_now_sh(23), 8, 23).astimezone(SH)
    assert (nxt.day, nxt.hour) == (11, 8)
    assert policy.risk_signal("系统检测到操作过于频繁，请完成滑动验证", ["验证码", "滑动验证"]) == "滑动验证"
    assert policy.risk_signal("作品未见异常", ["验证码"]) is None


def test_script_params_command_and_parse():
    p = script.build_params(file_path="/workspace/uploads/a.mp4", title="t", intro="i", topics=["装修"], declaration="ai",
                            hot_word=None, visibility="private", schedule_at=None, dry_run=True, simulate_risk=False,
                            risk_patterns=["验证码"], upload_timeout_seconds=300, evidence_path="tmp/e.png")
    assert p["declaration_label"] == "内容由AI生成" and p["visibility_label"] == "仅自己可见" and p["upload_timeout_ms"] == 300000
    cmd = script.build_command(p)
    assert cmd.startswith(": obx-desktop-publish; bash -c ")
    assert "./node_modules/.bin/tsx" in cmd and "tmp/obx-publish.ts" not in cmd
    assert len(cmd) < 8000  # gzip keeps it well under the action-server command limits
    assert script.parse_output("noise\nOBX_RESULT {\"ok\": true, \"item_id\": \"1\"}")["item_id"] == "1"
    with pytest.raises(ValueError):
        script.parse_output("nothing")


def test_publish_script_runs_from_readonly_installation_without_writing(tmp_path):
    import subprocess
    skill = tmp_path / "skill's folder"
    binary = skill / "node_modules" / ".bin" / "tsx"
    binary.parent.mkdir(parents=True)
    # Execute the real shell pipeline. The interpreter receives the full
    # script over stdin even when no installation tmp directory exists.
    binary.write_text('#!/usr/bin/env python3\nimport sys\ns=sys.stdin.read()\n'
                      'assert "async function main()" in s\n'
                      'print(\'OBX_RESULT {"ok":true}\')\n')
    binary.chmod(0o555)
    skill.chmod(0o555)
    try:
        proc = subprocess.run(script.build_command({}, skill_dir=str(skill)),
            shell=True, executable="/bin/sh", capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert script.parse_output(proc.stdout)["ok"] is True
        assert not (skill / "tmp").exists()
    finally:
        skill.chmod(0o755)


def test_args_validation():
    with pytest.raises(ValidationError):
        DesktopPublishArgs(action="publish", asset_id="a")
    with pytest.raises(ValidationError):
        DesktopPublishArgs(action="publish", asset_id="a", title="t", schedule_at="tomorrow 10:00")
    with pytest.raises(ValidationError):
        DesktopPublishArgs(action="publish", asset_id="a", title="t", topics=["#装修"])
    DesktopPublishArgs(action="publish", asset_id="a", title="t", schedule_at="2026-09-11 10:00", topics=["装修"])


# ── service with a fake desktop ─────────────────────────────────────────────
@pytest.fixture
async def world(monkeypatch):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.platform_account import PlatformAccount

    state = {"result": None, "runs": [], "prepare_fail": None}
    ws = "w_" + uuid.uuid4().hex[:8]
    uid = "u_" + uuid.uuid4().hex[:8]
    aid = "asset_" + uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(FileAsset(id=aid, user_id=uid, workspace_id=ws, session_id="s1", project_id=None, name="final.mp4",
                         oss_key=f"assets/{uid}/{aid}/final.mp4", mime="video/mp4", size=10, status="ready", source="agent",
                         transient=False, created_at=now))
        acct = PlatformAccount(id="pa_" + uuid.uuid4().hex[:8], workspace_id=ws, bound_by_user_id=uid, platform="douyin_creator",
                               auth_kind="desktop_cookie", external_id="uid-1", nickname="测试号", status="bound", desktop_id="ecd-test",
                               bound_at=now, created_at=now, updated_at=now)
        db.add(acct)
    state.update({"ws": ws, "uid": uid, "aid": aid, "acct": acct.id})

    async def workspace_desktop(workspace_id):
        return {"desktop_id": "ecd-test", "workspace_id": workspace_id}

    async def prepare_desktop(caller, record, asset):
        if state["prepare_fail"]:
            raise state["prepare_fail"]
        return object(), f"/workspace/uploads/{asset.name}"

    async def run_script(caller, record, params, *, timeout_s):
        state["runs"].append(params)
        return state["result"]

    monkeypatch.setattr("platforms.desktop.service.workspace_desktop", workspace_desktop)
    monkeypatch.setattr(svc, "prepare_desktop", prepare_desktop)
    monkeypatch.setattr(svc, "run_script_on_desktop", run_script)
    # deterministic clock inside the posting window
    monkeypatch.setattr(svc, "_now", lambda: _now_sh(10))
    monkeypatch.setattr(policy, "_aware", policy._aware)
    return state


def _ctx(w):
    return ToolContext(user_id=w["uid"], workspace_id=w["ws"], session_id="s1", message_id="m1", part_id="p1")


OK_RESULT = {"ok": True, "step": "readback", "steps": ["goto", "upload", "publish", "readback"], "item_id": "7681000000000000001",
             "item_url": "https://www.douyin.com/video/7681000000000000001", "declaration_row": "内容由AI生成",
             "visibility": {"found": True, "checked": True}, "upload": {"ms": 2000}, "publish_ms": 1200,
             "summary": {"title": "标题", "counters": ["2/30"]}, "evidence": "tmp/e.png", "final_url": "https://creator.douyin.com/creator-micro/content/manage"}


async def test_precheck_then_publish_records_job_and_counts_budget(world, monkeypatch):
    from db.base import get_db_session
    from db.models.notification import Notification
    from sqlalchemy import select

    ctx = _ctx(world)
    pre = await execute(DesktopPublishArgs(action="precheck"), ctx)
    assert pre.metadata["mode"] == "auto" and pre.metadata["login_ok"] and pre.metadata["can_auto_publish"] is True
    assert pre.metadata["budget"]["today"] == 0
    world["result"] = OK_RESULT
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题", intro="简介", topics=["装修"],
                                         visibility="private"), ctx)
    assert r.metadata["status"] == "submitted" and r.metadata["item_id"] == "7681000000000000001"
    assert "Approval and public visibility are not confirmed" in r.output
    from db.models.publish_job import PublishJob
    async with get_db_session() as db:
        job = await db.get(PublishJob, r.metadata["job_id"])
        assert job.status == "submitted" and job.published_at is None
    params = world["runs"][-1]
    assert params["file_path"] == "/workspace/uploads/final.mp4" and params["visibility_label"] == "仅自己可见" and params["topics"] == ["装修"]
    st = await execute(DesktopPublishArgs(action="status"), ctx)
    assert st.metadata["jobs"][0]["status"] == "submitted" and st.metadata["jobs"][0]["item_id"] == "7681000000000000001"
    # the account's budget now shows one post today, and the interval blocks an immediate second post
    pre2 = await execute(DesktopPublishArgs(action="precheck"), ctx)
    assert pre2.metadata["budget"]["today"] == 1 and pre2.metadata["budget"]["allowed"] is False and "分钟" in pre2.metadata["budget"]["reason"]
    blocked = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="第二条"), ctx)
    assert blocked.metadata["refused"] and blocked.metadata["next_allowed_at"] and len(world["runs"]) == 1
    async with get_db_session() as db:
        kinds = (await db.execute(select(Notification.kind).where(Notification.workspace_id == world["ws"]))).scalars().all()
    assert "publish_done" in kinds


async def test_dry_run_is_recorded_as_draft_and_not_counted(world):
    ctx = _ctx(world)
    world["result"] = {**OK_RESULT, "step": "save_draft", "item_id": None, "final_url": "https://creator.douyin.com/creator-micro/content/upload"}
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="演练", dry_run=True), ctx)
    assert r.metadata["status"] == "draft" and world["runs"][-1]["dry_run"] is True
    pre = await execute(DesktopPublishArgs(action="precheck"), ctx)
    assert pre.metadata["budget"]["today"] == 0 and pre.metadata["can_auto_publish"] is True


async def test_ninety_minute_boundary_blocks_before_and_allows_at_boundary(world, monkeypatch):
    """A refused retry must never reach the desktop or create another job."""
    ctx = _ctx(world)
    start = _now_sh(10)
    world["result"] = OK_RESULT
    args = DesktopPublishArgs(action="publish", asset_id=world["aid"], title="间隔验收", visibility="private")
    assert (await execute(args, ctx)).metadata["status"] == "submitted"
    monkeypatch.setattr(svc, "_now", lambda: start + timedelta(minutes=90) - timedelta(seconds=1))
    denied = await execute(args, ctx)
    assert denied.metadata["refused"] and not denied.metadata["degrade"]
    assert len(world["runs"]) == 1
    assert len((await execute(DesktopPublishArgs(action="status"), ctx)).metadata["jobs"]) == 1
    monkeypatch.setattr(svc, "_now", lambda: start + timedelta(minutes=90))
    assert (await execute(args, ctx)).metadata["status"] == "submitted"
    assert len(world["runs"]) == 2


async def test_fourth_daily_publish_is_refused_before_desktop_then_next_day_resets(world, monkeypatch):
    """Three spaced posts consume the day; neither retry nor a new day double-counts."""
    ctx = _ctx(world)
    start = _now_sh(10)
    world["result"] = OK_RESULT
    args = DesktopPublishArgs(action="publish", asset_id=world["aid"], title="日限额验收", visibility="private")
    for i in range(3):
        monkeypatch.setattr(svc, "_now", lambda i=i: start + timedelta(minutes=90 * i))
        assert (await execute(args, ctx)).metadata["status"] == "submitted"
    monkeypatch.setattr(svc, "_now", lambda: start + timedelta(minutes=90 * 3))
    pre = await execute(DesktopPublishArgs(action="precheck"), ctx)
    assert pre.metadata["budget"]["today"] == 3
    denied = await execute(args, ctx)
    assert denied.metadata["refused"] and "每日上限 3" in denied.output
    assert len(world["runs"]) == 3
    assert len((await execute(DesktopPublishArgs(action="status"), ctx)).metadata["jobs"]) == 3
    monkeypatch.setattr(svc, "_now", lambda: (start + timedelta(days=1)).astimezone(SH).replace(hour=8, minute=0))
    pre = await execute(DesktopPublishArgs(action="precheck"), ctx)
    assert pre.metadata["budget"]["today"] == 0 and pre.metadata["can_auto_publish"]


async def test_outside_posting_window_refuses_before_upload(world, monkeypatch):
    ctx = _ctx(world)
    world["result"] = OK_RESULT
    args = DesktopPublishArgs(action="publish", asset_id=world["aid"], title="时段验收", visibility="private")
    for hour in (7, 23):
        monkeypatch.setattr(svc, "_now", lambda hour=hour: _now_sh(hour))
        denied = await execute(args, ctx)
        assert denied.metadata["refused"] and "发布时段" in denied.output
        assert not world["runs"]


async def test_risk_signal_trips_breaker_degrades_and_notifies(world):
    from db.base import get_db_session
    from db.models.notification import Notification
    from db.models.platform_account import PlatformAccount
    from sqlalchemy import select

    ctx = _ctx(world)
    world["result"] = {"ok": False, "step": "publish", "steps": ["goto", "upload", "publish"], "risk": "滑动验证",
                       "error": "risk signal after publish click: 滑动验证", "evidence": "tmp/e.png", "risk_evidence": "tmp/e-risk.png"}
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert r.metadata["refused"] and r.metadata["degrade"] is True and "douyin_publish" in r.output and "滑动验证" in r.output
    async with get_db_session() as db:
        acct = await db.get(PlatformAccount, world["acct"])
        assert acct.auto_publish_disabled_at is not None and "滑动验证" in acct.auto_publish_disabled_reason
        kinds = (await db.execute(select(Notification.kind).where(Notification.workspace_id == world["ws"]))).scalars().all()
    assert "desktop_publish_degraded" in kinds
    # breaker: the next attempt is package mode without touching the desktop
    pre = await execute(DesktopPublishArgs(action="precheck"), ctx)
    assert pre.metadata["mode"] == "package" and pre.metadata["can_auto_publish"] is False
    again = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert again.metadata["degrade"] is True and len(world["runs"]) == 1
    st = await execute(DesktopPublishArgs(action="status"), ctx)
    assert st.metadata["jobs"][0]["status"] == "failed" and "risk" in st.metadata["jobs"][0]["error"]
    # a person re-enables
    en = await execute(DesktopPublishArgs(action="enable_auto"), ctx)
    assert en.metadata["enabled"] is True
    assert (await execute(DesktopPublishArgs(action="precheck"), ctx)).metadata["mode"] == "auto"


async def test_login_expired_and_package_default_and_foreign_asset(world, monkeypatch):
    from core.config import get_config
    from db.base import get_db_session
    from db.models.platform_account import PlatformAccount

    ctx = _ctx(world)
    world["result"] = {"ok": False, "step": "goto", "steps": ["goto"], "login_expired": True, "error": "not logged in: https://creator.douyin.com/login"}
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert r.metadata["login_expired"] is True and r.metadata["refused"]
    # account marked expired by the probe → refused before any desktop work
    async with get_db_session() as db:
        acct = await db.get(PlatformAccount, world["acct"]); acct.status = "expired"
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert r.metadata["login_expired"] is True and len(world["runs"]) == 1 and "desktop_login" in r.output
    async with get_db_session() as db:
        acct = await db.get(PlatformAccount, world["acct"]); acct.status = "bound"
    # deployment default = package → degrade without desktop
    monkeypatch.setattr(get_config().desktop_publish, "default_mode", "package")
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert r.metadata["degrade"] is True and len(world["runs"]) == 1
    # someone else's asset / too long title are refused before any desktop work
    r = await execute(DesktopPublishArgs(action="publish", asset_id="asset_nope", title="标题", mode="auto"), _ctx({**world, "uid": "u_other"}))
    assert r.metadata["refused"] and "asset_id" in r.output
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="一" * 31, mode="auto"), ctx)
    assert "上限 30" in r.output and len(world["runs"]) == 1
    # explicit auto from a template overrides the package default
    world["result"] = OK_RESULT
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题", mode="auto"), ctx)
    assert r.metadata["status"] == "submitted"
    monkeypatch.setattr(get_config().desktop_publish, "default_mode", "auto")


async def test_registration_and_skill():
    from agent.agent import build_only_tools, get_agent
    from tool.framework.registry import register_builtin_tools
    register_builtin_tools()
    from agent.tools.intent_packs import registered_intent_packs
    from publish.desktop_tool import desktop_publish_tool

    assert "desktop_publish" in build_only_tools() and "desktop_publish" in get_agent("build").tools
    assert "desktop_publish" in registered_intent_packs().members("video")
    assert desktop_publish_tool.sandbox_required is False and desktop_publish_tool.parallel_safe is False
    from skill.provider import ScopeKey, skill_registry_for

    registry = skill_registry_for(None)
    snapshot = await registry.snapshot(ScopeKey())
    names = {s.name: await registry.load(snapshot, s.name, scope=ScopeKey()) for s in snapshot.skills}
    assert "douyin-desktop-publish" in names
    body = names["douyin-desktop-publish"].content
    assert "desktop_publish" in body and "douyin_publish" in body and "≤ 30" in body


# ── failure classes: retry / login / degrade never blur into each other ──────
def test_script_reads_the_video_from_the_desktop_over_cdp():
    from publish import desktop_script as script

    src = script.build_script(script.build_params(
        file_path="/workspace/uploads/big.mp4", title="t", intro="", topics=[], declaration="ai", hot_word=None,
        visibility="public", schedule_at=None, dry_run=False, simulate_risk=False, risk_patterns=["验证码"],
        upload_timeout_seconds=420, evidence_path="tmp/e.png"))
    # local path handed to Chrome — no relay transfer, no 50 MB ceiling
    assert "DOM.setFileInputFiles" in src and "files: [P.file_path]" in src
    # Failed local attachment must not start an unbounded relay upload.
    assert "setInputFiles(P.file_path" not in src


async def test_transport_failure_is_retryable_and_never_degrades(world):
    ctx = _ctx(world)
    world["prepare_fail"] = RuntimeError("BrowserNotRunning: locator.setInputFiles: Cannot transfer files larger than 50Mb")
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert r.metadata["refused"] and r.metadata["retryable"] is True
    assert r.metadata["degrade"] is False and r.metadata["login_expired"] is False
    assert "再试一次" in r.output and "retryable=true" in r.output
    assert "douyin_publish(action=publish" not in r.output and "授权" not in r.output.replace("不要出授权二维码", "").replace("no authorization QR", "")
    st = await execute(DesktopPublishArgs(action="status"), ctx)
    assert st.metadata["jobs"][0]["status"] == "failed" and "50Mb" in st.metadata["jobs"][0]["error"]
    # a failed attempt does not spend the day's budget
    pre = await execute(DesktopPublishArgs(action="precheck"), ctx)
    assert pre.metadata["budget"]["today"] == 0 and pre.metadata["can_auto_publish"] is True


async def test_page_failure_before_publish_click_retries_after_click_does_not(world):
    ctx = _ctx(world)
    world["result"] = {"ok": False, "step": "wait_upload", "steps": ["goto", "upload", "wait_upload"],
                       "error": "upload did not finish within 420000ms (last 87%)"}
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert r.metadata["retryable"] is True and r.metadata["degrade"] is False and "wait_upload" in r.output
    world["result"] = {"ok": False, "step": "readback", "steps": ["goto", "upload", "publish", "readback"],
                       "error": "publish outcome unclear: url=https://creator.douyin.com/creator-micro/content/upload"}
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert r.metadata["retryable"] is False and r.metadata["degrade"] is False
    assert "结果不明" in r.output and "status" in r.output


async def test_login_expired_never_points_at_the_qr_route(world):
    from db.base import get_db_session
    from db.models.platform_account import PlatformAccount

    ctx = _ctx(world)
    async with get_db_session() as db:
        acct = await db.get(PlatformAccount, world["acct"]); acct.status = "expired"
    pre = await execute(DesktopPublishArgs(action="precheck"), ctx)
    assert pre.metadata["login_ok"] is False and "desktop_login" in pre.output and "or use douyin_publish" not in pre.output
    r = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    assert r.metadata["login_expired"] is True and r.metadata["retryable"] is False and r.metadata["degrade"] is False
    assert "douyin_publish(action=publish" not in r.output and "视频留着" in r.output


async def test_status_verifies_existing_submission_without_republishing(world, monkeypatch):
    from platforms.desktop import service as desktop
    ctx = _ctx(world)
    world["result"] = {"ok": False, "step": "readback", "error": "lost receipt"}
    failed = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    job_id = failed.metadata["job_id"]
    probes = []
    original_command = script.verification_command
    def bounded_command(**kwargs):
        # A later same-title upload must not settle this earlier attempt.
        assert kwargs["created_before"] == int(svc._now().timestamp()) + 5
        return original_command(**kwargs)
    monkeypatch.setattr(script, "verification_command", bounded_command)
    async def verify(record, command, **kwargs):
        probes.append(command)
        assert kwargs["operation"] == "publish.verify"
        return {"ok": True, "item_id": "matched-submission", "publication_state": "submitted"}
    monkeypatch.setattr(desktop, "run_command_on_desktop", verify)
    result = await execute(DesktopPublishArgs(action="status", job_id=job_id, verify=True), ctx)
    assert result.metadata["business_outcome"] == "succeeded", result.output
    assert result.metadata["business_target"] == world["aid"]
    assert result.metadata["jobs"][0]["status"] == "submitted"
    assert result.metadata["jobs"][0]["published_at"] is None
    assert len(world["runs"]) == len(probes) == 1
    foreign = await execute(DesktopPublishArgs(action="status", job_id=job_id, verify=True),
        ToolContext(user_id="someone-else", workspace_id=world["ws"], session_id="s2"))
    assert foreign.metadata["error"] and len(probes) == 1


async def test_success_flag_without_platform_receipt_remains_unknown(world):
    from db.base import get_db_session
    from db.models.publish_job import PublishJob
    world["result"] = {**OK_RESULT, "item_id": None}
    result = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), _ctx(world))
    assert result.metadata["error"] and not result.metadata["retryable"]
    async with get_db_session() as db:
        job = await db.get(PublishJob, result.metadata["job_id"])
        assert job.status == "unknown" and job.published_at is None


async def test_receipt_verification_cannot_replace_an_existing_item(world, monkeypatch):
    from db.base import get_db_session
    from db.models.publish_job import PublishJob
    world["result"] = dict(OK_RESULT)
    ctx = _ctx(world)
    submitted = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    async def different_item(*args, **kwargs):
        return {"ok": True, "item_id": "a-later-video-with-the-same-title"}
    monkeypatch.setattr("platforms.desktop.service.run_command_on_desktop", different_item)
    result = await execute(DesktopPublishArgs(action="status", job_id=submitted.metadata["job_id"], verify=True), ctx)
    assert result.metadata.get("error") is True
    async with get_db_session() as db:
        job = await db.get(PublishJob, submitted.metadata["job_id"])
        assert job.item_id == OK_RESULT["item_id"] and job.status == "submitted"


async def test_running_publication_cannot_be_settled_by_a_readonly_probe(world, monkeypatch):
    from db.base import get_db_session
    from db.models.publish_job import PublishJob
    world["result"] = dict(OK_RESULT)
    ctx = _ctx(world)
    submitted = await execute(DesktopPublishArgs(action="publish", asset_id=world["aid"], title="标题"), ctx)
    async with get_db_session() as db:
        job = await db.get(PublishJob, submitted.metadata["job_id"])
        job.status, job.item_id = "pending", None
    probes = []
    async def verify(*args, **kwargs):
        probes.append(kwargs)
        return {"ok": True, "item_id": "unrelated"}
    monkeypatch.setattr("platforms.desktop.service.run_command_on_desktop", verify)
    result = await execute(DesktopPublishArgs(action="status", job_id=submitted.metadata["job_id"], verify=True), ctx)
    assert result.metadata.get("error") is True and not probes
    async with get_db_session() as db:
        job = await db.get(PublishJob, submitted.metadata["job_id"])
        assert job.status == "pending" and job.item_id is None


async def test_publishing_hints_route_a_plain_request_to_the_desktop_skill():
    from publish.douyin_tool import DOUYIN_PUBLISH_DESCRIPTION
    from publish.desktop_tool import DESKTOP_PUBLISH_DESCRIPTION

    from skill.provider import ScopeKey, skill_registry_for

    registry = skill_registry_for(None)
    snapshot = await registry.snapshot(ScopeKey())
    names = {s.name: await registry.load(snapshot, s.name, scope=ScopeKey()) for s in snapshot.skills}
    # the video skill hands a delivered film to the desktop route, not the QR route
    assert "`douyin-desktop-publish`" in names["video-production"].content
    assert "`douyin-publish` skill (load it" not in names["video-production"].content
    desk, qr = names["douyin-desktop-publish"], names["douyin-publish"]
    for word in ("发布", "发抖音", "投稿"):
        assert word in desk.description
    assert "fallback" in qr.description.lower() and "douyin-desktop-publish" in qr.description
    # the absolute claims that produced "无法绕过" are gone; the skills now forbid that wording
    assert "抖音不允许应用替用户发布" not in qr.content and "无法绕过" not in DOUYIN_PUBLISH_DESCRIPTION
    assert "不对用户说「平台不允许 / 无法绕过" in desk.content and "不对用户说「平台不允许 / 无法绕过" in qr.content
    assert "retryable" in desk.content and "login_expired" in desk.content and "degrade" in desk.content
    assert "DEFAULT" in DESKTOP_PUBLISH_DESCRIPTION and "FALLBACK" in DOUYIN_PUBLISH_DESCRIPTION
