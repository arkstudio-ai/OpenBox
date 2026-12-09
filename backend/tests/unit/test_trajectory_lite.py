"""Lite admin view (4bb0d546:docs/SESSION_TRAJECTORY_LITE_PLAN.md): turn summaries, their reads and the label dictionary."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from tests.unit.test_worker_projection_support import (AT, FIXTURES, Ingest, Metrics, add_meta, add_trajectory,  # noqa: F401
    blobs, load_fixture, project_all, settings, trace_db)
from trajectory import lite, turns
from trajectory import auth as trajectory_auth
from trajectory.ops import turns_backfill
from trajectory.store.database import trace_session
from trajectory.store.models import SessionTrajectory, TrajectoryRecord, TrajectoryTurnSummary
from trajectory.types import TrajectoryError, iso
from trajectory.worker.projection import ProjectionService

SESSION_FIXTURE = next(path for path in FIXTURES if path.stem == "session_v1")
NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)


def _record(record_id, kind, seq, *, status="completed", turn_id="turn_x", title=None, started=None, finished=None,
            end_seq=None, preview=None, reason=None, usage=None, message_id=None, agent_id="agent_main"):
    started_at = iso(AT + timedelta(seconds=started if started is not None else seq))
    return {"record_id": record_id, "kind": kind, "title": title or kind, "preview": preview, "result_preview": None,
            "status": status, "status_reason": reason, "turn_id": turn_id, "run_id": "run_x", "agent_id": agent_id,
            "message_id": message_id, "start_seq": str(seq), "end_seq": str(end_seq) if end_seq else None,
            "as_of_seq": str(end_seq or seq), "started_at": started_at,
            "finished_at": iso(AT + timedelta(seconds=finished)) if finished is not None else None,
            "duration_ms": None, "timing_source": None, "usage": usage or {}}


def _base(**run):
    return [_record("user:m1", "user", 1, status="accepted", preview="发一条视频", message_id="m1"),
            _record("turn:turn_x", "turn", 2, status="running"),
            _record("run:run_x", "run", 3, status=run.get("status", "running"), end_seq=run.get("end_seq"),
                    finished=run.get("finished"), reason=run.get("reason"))]


# -- Rules (§6.2) --

def test_waiting_wins_over_every_other_fact():
    records = _base(status="waiting", end_seq=9, finished=9) + [
        _record("question:q1", "question", 8, status="waiting"),
        _record("tool:c1", "tool", 5, status="failed", title="desktop_publish", reason="login_expired")]
    derived = turns.derive(records)
    assert (derived["status"], derived["waiting_kind"]) == ("waiting", "question")
    assert derived["finished_at"] is None and derived["duration_ms"] is None
    # A run that finished waiting without a still-open question is waiting on the (recorded) question kind.
    assert turns.derive(_base(status="waiting", end_seq=9, finished=9))["waiting_kind"] == "question"


def test_failed_run_names_its_reason_and_falls_back_to_the_failed_step():
    with_reason = turns.derive(_base(status="failed", end_seq=9, finished=9, reason="model refused"))
    assert (with_reason["status"], with_reason["status_reason"]) == ("failed", "model refused")
    without = turns.derive(_base(status="failed", end_seq=9, finished=9) + [
        _record("tool:c1", "tool", 5, status="failed", title="desktop_publish", reason="login_expired", finished=6)])
    assert without["status_reason"] == "login_expired"


def test_replay_recovers_timeout_reason_and_excludes_idle_time_between_runs():
    from agent.model.stream_deadline import ModelResponseDeadline

    notice = str(ModelResponseDeadline("first_progress"))
    # Older traces put the public error on the committed message only.
    data = {"data": {"message": {"error": {"code": "LLM_ERROR", "message": notice}}}}
    failure = _record("assistant:failure", "assistant", 9, status="failed")
    first = _record("run:first", "run", 2, started=1, finished=31)
    second = _record("run:second", "run", 5, started=1000, finished=1030)
    summary = {"status": "failed", "duration_ms": 1_029_000, "status_reason": None}
    lite.summarize_execution(summary, [first, second, turns.with_data(failure, data)])
    assert summary == {"status": "failed", "duration_ms": 1_029_000,
                       "active_duration_ms": 60_000, "status_reason": notice}
    assert lite.replay_events([(failure, data)], "agent_main")[0]["status_reason"] == notice
    assistant_failed = turns.derive(_base(status="completed", end_seq=9, finished=9) + [
        _record("assistant:r1", "assistant", 4, status="failed", reason="context overflow")])
    assert (assistant_failed["status"], assistant_failed["status_reason"]) == ("failed", "context overflow")


def test_cancelled_interrupted_and_resumed_turns():
    assert turns.derive(_base(status="interrupted", end_seq=9, finished=9))["status"] == "cancelled"
    interrupted = _base() + [_record("interrupt:e1", "interrupt", 6)]
    assert turns.derive(interrupted)["status"] == "cancelled"
    resumed = interrupted + [_record("resume:run_y", "resume", 7), _record("run:run_y", "run", 8, status="running")]
    assert turns.derive(resumed)["status"] == "running"


def test_finished_turns_split_on_failed_steps_and_count_tools():
    clean = turns.derive(_base(status="completed", end_seq=9, finished=9) + [
        _record("tool:c1", "tool", 5, title="video_generate", finished=6),
        _record("tool:c2", "tool", 6, title="video_generate", finished=7),
        _record("assistant:r1", "assistant", 7, preview="做好了", message_id="m2")])
    assert clean["status"] == "completed" and clean["status_reason"] is None
    assert clean["tool_counts"] == {"video_generate": {"total": 2, "failed": 0}} and clean["tool_failures"] == 0
    assert (clean["user_preview"], clean["assistant_preview"]) == ("发一条视频", "做好了")
    assert (clean["user_message_id"], clean["assistant_message_id"]) == ("m1", "m2")
    assert clean["duration_ms"] == 8000 and clean["first_seq"] == 1 and clean["last_seq"] == 9
    errors = turns.derive(_base(status="completed", end_seq=9, finished=9) + [
        _record("tool:c1", "tool", 5, title="hot_trends", status="failed", reason="upstream 502", finished=6),
        _record("job:j1", "job", 6, status="timed_out")])
    assert (errors["status"], errors["status_reason"]) == ("completed_with_errors", "upstream 502")
    assert errors["tool_failures"] == 2 and errors["job_count"] == 1
    # A turn record that finished closes the turn even when its run has no end (cron sessions never emit turn.finished,
    # ordinary sessions may lose the run.finished to a gap).
    closed_turn = _base() + [_record("turn:turn_x", "turn", 2, end_seq=9, finished=9)]
    assert turns.derive([row for row in closed_turn if row["record_id"] != "turn:turn_x" or row["end_seq"]])["status"] == "completed"


def test_follow_up_calls_are_not_the_assistants_reply():
    """Gaode 2026-11-17: the suggestions call's working notes were shown as what the assistant said."""
    reply = _record("assistant:r1", "assistant", 7, preview="trajectory-check", message_id="m2")
    notes = turns.with_data(_record("assistant:r2", "assistant", 8, preview="The user's goal was a connectivity check",
                                    message_id="m2"), {"data": {"purpose": "suggestions"}})
    chat = turns.with_data(reply, {"data": {"purpose": "chat"}})
    for spoken in (reply, chat):
        derived = turns.derive(_base(status="completed", end_seq=9, finished=9) + [spoken, notes])
        assert derived["assistant_preview"] == "trajectory-check" and derived["status"] == "completed"
    # Nor does a failed follow-up call fail a turn whose reply was delivered.
    broken = turns.with_data(_record("assistant:r2", "assistant", 8, status="failed", reason="overloaded"),
                             {"data": {"purpose": "suggestions"}})
    derived = turns.derive(_base(status="completed", end_seq=9, finished=9) + [reply, broken])
    assert derived["status"] == "completed" and derived["assistant_preview"] == "trajectory-check"


def test_running_turns_age_into_unknown_for_readers():
    derived = turns.derive(_base())
    assert derived["status"] == "running" and derived["last_activity_at"] == AT + timedelta(seconds=3)
    assert turns.effective_status("running", derived["last_activity_at"], at=derived["last_activity_at"] + timedelta(minutes=29), grace=30) == "running"
    assert turns.effective_status("running", derived["last_activity_at"], at=derived["last_activity_at"] + timedelta(minutes=31), grace=30) == "unknown"
    assert turns.effective_status("completed", None, at=NOW) == "completed"
    assert turns.derive([]) is None and turns.derive([_record("system:s", "system", 1, turn_id=None)]) is None


def test_usage_is_summed_only_when_known():
    rows = _base(status="completed", end_seq=9, finished=9) + [
        _record("request:r1", "request", 4, usage={"input_tokens": 40, "output_tokens": 8}),
        _record("request:r2", "request", 5)]
    derived = turns.derive(rows)
    assert (derived["request_count"], derived["input_tokens"], derived["output_tokens"], derived["usage_complete"]) == (2, 40, 8, False)
    unknown = turns.derive(_base(status="completed", end_seq=9, finished=9) + [_record("request:r2", "request", 5)])
    assert (unknown["input_tokens"], unknown["output_tokens"]) == (None, None)


# -- Projection and backfill --

async def _project_fixture(blobs, *, max_events=None):
    fixture = load_fixture(SESSION_FIXTURE)
    events = [{**event, "occurred_at": iso(event["occurred_at"])} for event in fixture["events"]]
    first = events[0]
    await add_meta(first["session_id"], first["user_id"], title="日志排查")
    await add_trajectory(first["trajectory_id"], first["session_id"], first["user_id"])
    await Ingest(blobs).append(first["trajectory_id"], events)
    service = ProjectionService(settings(), blob_store=blobs, metrics=Metrics())
    assert await project_all(service, first["trajectory_id"], max_events=max_events) == len(events)
    return first["trajectory_id"], first["session_id"], first["user_id"]


async def _turn_rows(trajectory_id):
    async with trace_session() as db:
        return (await db.scalars(select(TrajectoryTurnSummary).where(TrajectoryTurnSummary.trajectory_id == trajectory_id))).all()


def _assert_fixture_turn(row, trajectory_id):
    assert (row.trajectory_id, row.turn_id, row.status, row.waiting_kind) == (trajectory_id, "turn_a", "completed", None)
    assert (row.user_preview, row.assistant_preview) == ("检查日志", "完成")
    assert row.tool_counts == {"read": {"total": 1, "failed": 0}} and row.tool_failures == 0
    assert (row.request_count, row.input_tokens, row.output_tokens, row.usage_complete) == (3, 45, 10, False)
    assert (row.agent_count, row.retry_count, row.job_count, row.artifact_count) == (1, 1, 0, 0)
    assert row.user_message_id == "msg_user" and row.main_agent_id == "agent_a"
    assert row.finished_at is not None and row.duration_ms is not None and row.duration_ms > 0
    assert (row.first_seq, row.last_seq) == (1, 34)


@pytest.mark.parametrize("max_events", [None, 3], ids=["one batch", "small batches"])
async def test_projection_maintains_turn_summaries_and_the_turn_column(trace_db, blobs, max_events):
    trajectory_id, _, user_id = await _project_fixture(blobs, max_events=max_events)
    rows = await _turn_rows(trajectory_id)
    assert len(rows) == 1
    _assert_fixture_turn(rows[0], trajectory_id)
    assert rows[0].user_id == user_id and rows[0].applied_seq == 34
    async with trace_session() as db:
        columns = (await db.execute(select(TrajectoryRecord.record_id, TrajectoryRecord.turn_id).where(
            TrajectoryRecord.trajectory_id == trajectory_id))).all()
    assert columns and all(turn_id == "turn_a" for _, turn_id in columns)


async def test_backfill_fills_the_column_and_rebuilds_the_rows(trace_db, blobs):
    trajectory_id, _, _ = await _project_fixture(blobs)
    async with trace_session() as db:
        await db.execute(update(TrajectoryRecord).where(TrajectoryRecord.trajectory_id == trajectory_id).values(turn_id=None))
        await db.execute(TrajectoryTurnSummary.__table__.delete())
    assert await _turn_rows(trajectory_id) == []
    result = await turns_backfill.backfill_trajectory(trajectory_id, chunk=4)
    assert result == {"trajectory_id": trajectory_id, "skipped": False, "filled": 18, "turns": 1}
    rows = await _turn_rows(trajectory_id)
    _assert_fixture_turn(rows[0], trajectory_id)
    # Rerun: nothing left to fill, the row is recomputed identically.
    assert await turns_backfill.backfill_trajectory(trajectory_id) == {"trajectory_id": trajectory_id, "skipped": False,
                                                                       "filled": 0, "turns": 1}
    assert await turns_backfill.run([trajectory_id], None, 500) == 0


async def test_get_turn_classifies_the_steps(trace_db, blobs):
    trajectory_id, session_id, _ = await _project_fixture(blobs)
    async with trace_session() as db:
        trajectory = await db.get(SessionTrajectory, trajectory_id)
        result = await lite.get_turn(db, trajectory, "turn_a", at=NOW)
        with pytest.raises(LookupError):
            await lite.get_turn(db, trajectory, "turn_missing", at=NOW)
    assert result["summary"]["session_title"] == "日志排查" and result["summary"]["status"] == "completed"
    assert result["through_seq"] == "34" and result["labels_version"] == 1
    by_id = {step["record_id"]: step for step in result["steps"]}
    assert [step["record_id"] for step in result["steps"]] == sorted(by_id, key=lambda key: (int(by_id[key]["start_seq"]), key))
    assert by_id["user:msg_user"]["step_type"] == "user_input"
    tool = by_id["tool:call_a"]
    assert (tool["step_type"], tool["label"], tool["group"], tool["collapsible"]) == ("tool", "处理文件", "files", True)
    assert by_id["request:req_a"]["step_type"] == "hidden" and by_id["step:step_a"]["step_type"] == "hidden"
    assert by_id["agent:agent_child"]["step_type"] == "agent" and by_id["retry:evt_fixture_28"]["step_type"] == "retry"
    assert "data" not in tool and "blocks" not in tool


# -- Reads over seeded summaries --

async def _seed_turn(trajectory_id, session_id, user_id, turn_id, *, started, status="completed", preview=None,
                     assistant=None, tokens=(10, 2), workspace_id="ws_a", last_activity=None):
    moment = NOW - timedelta(hours=started)
    async with trace_session() as db:
        if await db.get(SessionTrajectory, trajectory_id) is None:
            db.add(SessionTrajectory(id=trajectory_id, user_id=user_id, session_id=session_id, workspace_id=workspace_id,
                                     started_at=moment, updated_at=moment, last_activity_at=moment))
            await db.flush()
        db.add(TrajectoryTurnSummary(trajectory_id=trajectory_id, turn_id=turn_id, session_id=session_id, user_id=user_id,
            workspace_id=workspace_id, started_at=moment, finished_at=moment if status not in {"running", "waiting"} else None,
            last_activity_at=last_activity or moment, duration_ms=1000, status=status, status_reason=None,
            waiting_kind="question" if status == "waiting" else None, user_preview=preview, assistant_preview=assistant,
            tool_counts={}, request_count=1, input_tokens=tokens[0], output_tokens=tokens[1], usage_complete=True,
            first_seq=1, last_seq=5, applied_seq=5))


async def _seed_users():
    await add_meta("s_a1", "user_a", username="张店长", email="zhang@example.test", title="国庆视频")
    await add_meta("s_a2", "user_a", title="日常运营", user=False)
    await add_meta("s_b1", "user_b", username="老王", email="wang@example.test")
    await add_meta("s_c1", "user_c", username="旧用户")
    await _seed_turn("t_a1", "s_a1", "user_a", "a1", started=1, status="failed", preview="发视频", assistant="登录过期")
    await _seed_turn("t_a1", "s_a1", "user_a", "a2", started=2, status="waiting", preview="扫好了")
    await _seed_turn("t_a2", "s_a2", "user_a", "a3", started=30, status="completed", preview="看热点", tokens=(5, 1))
    await _seed_turn("t_b1", "s_b1", "user_b", "b1", started=3, status="running", preview="写文案",
                     last_activity=NOW - timedelta(minutes=5))
    await _seed_turn("t_b1", "s_b1", "user_b", "b2", started=4, status="running", preview="早上的任务",
                     last_activity=NOW - timedelta(hours=4))
    await _seed_turn("t_c1", "s_c1", "user_c", "c1", started=24 * 20, status="completed", preview="很久以前")


async def test_list_users_aggregates_orders_filters_and_pages(trace_db):
    await _seed_users()
    week = NOW - timedelta(days=7)
    async with trace_session() as db:
        page = await lite.list_users(db, activity_from=week, activity_to=NOW, at=NOW)
        # user_b's running turn was active 5 minutes ago; user_a's newest activity is an hour old.
        assert [item["user"]["user_id"] for item in page["items"]] == ["user_b", "user_a"] and not page["has_more"]
        b, a = page["items"]
        assert a["user"] == {"user_id": "user_a", "username": "张店长", "email": "zhang@example.test"}
        assert (a["turns"], a["failed_turns"], a["waiting_turns"], a["sessions"]) == (3, 1, 1, 2)
        assert (a["input_tokens"], a["output_tokens"], a["current_status"]) == (25, 5, "failed")
        assert (b["turns"], b["running_turns"], b["current_status"]) == (2, 2, "running")
        assert (await lite.list_users(db, has_failures=True, activity_from=week, at=NOW))["items"][0]["user"]["user_id"] == "user_a"
        assert [item["user"]["user_id"] for item in (await lite.list_users(db, active_only=True, activity_from=week, at=NOW))["items"]] == ["user_b", "user_a"]
        assert [item["user"]["user_id"] for item in (await lite.list_users(db, q="老王", activity_from=week, at=NOW))["items"]] == ["user_b"]
        everyone = await lite.list_users(db, at=NOW)
        assert [item["user"]["user_id"] for item in everyone["items"]] == ["user_b", "user_a", "user_c"]
        first = await lite.list_users(db, limit=1, at=NOW)
        assert [item["user"]["user_id"] for item in first["items"]] == ["user_b"] and first["has_more"]
        second = await lite.list_users(db, limit=1, cursor=first["next_cursor"], at=NOW)
        assert [item["user"]["user_id"] for item in second["items"]] == ["user_a"] and second["has_more"]
        third = await lite.list_users(db, limit=1, cursor=second["next_cursor"], at=NOW)
        assert [item["user"]["user_id"] for item in third["items"]] == ["user_c"] and not third["has_more"]
        with pytest.raises(TrajectoryError):
            await lite.list_users(db, limit=1, cursor=first["next_cursor"], q="x", at=NOW)
        with pytest.raises(TrajectoryError):
            await lite.list_users(db, activity_from=NOW, activity_to=week, at=NOW)


async def test_list_user_turns_filters_statuses_search_and_pages(trace_db, monkeypatch):
    monkeypatch.setenv("TRAJECTORY_LITE_RUNNING_GRACE_MINUTES", "30")
    await _seed_users()
    async with trace_session() as db:
        page = await lite.list_user_turns(db, "user_a", at=NOW)
        assert [item["turn_id"] for item in page["items"]] == ["a1", "a2", "a3"]
        assert page["items"][0]["session_title"] == "国庆视频" and page["items"][0]["status"] == "failed"
        assert (await lite.list_user_turns(db, "user_a", statuses=["waiting"], at=NOW))["items"][0]["turn_id"] == "a2"
        assert [item["turn_id"] for item in (await lite.list_user_turns(db, "user_a", session_id="s_a2", at=NOW))["items"]] == ["a3"]
        assert [item["turn_id"] for item in (await lite.list_user_turns(db, "user_a", q="热点", at=NOW))["items"]] == ["a3"]
        running = await lite.list_user_turns(db, "user_b", statuses=["running"], at=NOW)
        assert [(item["turn_id"], item["status"]) for item in running["items"]] == [("b1", "running")]
        unknown = await lite.list_user_turns(db, "user_b", statuses=["unknown"], at=NOW)
        assert [(item["turn_id"], item["status"]) for item in unknown["items"]] == [("b2", "unknown")]
        both = await lite.list_user_turns(db, "user_b", statuses=["running", "unknown"], at=NOW)
        assert [item["turn_id"] for item in both["items"]] == ["b1", "b2"]
        first = await lite.list_user_turns(db, "user_a", limit=2, at=NOW)
        assert [item["turn_id"] for item in first["items"]] == ["a1", "a2"] and first["has_more"]
        rest = await lite.list_user_turns(db, "user_a", limit=2, cursor=first["next_cursor"], at=NOW)
        assert [item["turn_id"] for item in rest["items"]] == ["a3"] and not rest["has_more"]
        with pytest.raises(TrajectoryError):
            await lite.list_user_turns(db, "user_a", statuses=["done"], at=NOW)
        with pytest.raises(TrajectoryError):
            await lite.list_user_turns(db, "user_a", limit=2, cursor=first["next_cursor"], q="x", at=NOW)
        assert (await lite.list_user_turns(db, "nobody", at=NOW)) == {"items": [], "next_cursor": None, "has_more": False}


@pytest.mark.asyncio
async def test_list_user_turns_oldest_first_pages_forward(trace_db):
    await _seed_users()
    async with trace_session() as db:
        first = await lite.list_user_turns(db, "user_a", limit=2, order="asc", at=NOW)
        assert [item["turn_id"] for item in first["items"]] == ["a3", "a2"] and first["has_more"]
        rest = await lite.list_user_turns(db, "user_a", limit=2, order="asc", cursor=first["next_cursor"], at=NOW)
        assert [item["turn_id"] for item in rest["items"]] == ["a1"] and not rest["has_more"]
        # A cursor reads one direction only, and the default list keeps accepting its own.
        with pytest.raises(TrajectoryError):
            await lite.list_user_turns(db, "user_a", limit=2, cursor=first["next_cursor"], at=NOW)
        newest = await lite.list_user_turns(db, "user_a", limit=2, order="desc", at=NOW)
        assert [item["turn_id"] for item in (await lite.list_user_turns(
            db, "user_a", limit=2, cursor=newest["next_cursor"], at=NOW))["items"]] == ["a3"]
        with pytest.raises(TrajectoryError):
            await lite.list_user_turns(db, "user_a", order="sideways", at=NOW)


async def test_audience_filters_users_and_turns(trace_db, monkeypatch):
    await _seed_users()
    import trajectory.audience as audience

    async def only_b(viewer_id, targets):
        assert viewer_id == "admin"
        return {target["session_id"] for target in targets if target["session_id"] == "s_b1"}
    monkeypatch.setattr(audience, "visible_sessions", only_b)
    async with trace_session() as db:
        users = await lite.list_users(db, viewer_id="admin", at=NOW)
        assert [item["user"]["user_id"] for item in users["items"]] == ["user_b"]
        assert (await lite.list_user_turns(db, "user_a", viewer_id="admin", at=NOW))["items"] == []
        assert len((await lite.list_user_turns(db, "user_b", viewer_id="admin", at=NOW))["items"]) == 2

    async def all_but_a1(viewer_id, targets):
        # user_a's newest session is private to the viewer: the user is listed by what is left, and the page
        # is ordered by that shown activity rather than by the hidden session.
        return {target["session_id"] for target in targets if target["session_id"] != "s_a1"}
    monkeypatch.setattr(audience, "visible_sessions", all_but_a1)
    async with trace_session() as db:
        users = await lite.list_users(db, viewer_id="admin", at=NOW)
        assert [(item["user"]["user_id"], item["turns"]) for item in users["items"]] == [("user_b", 2), ("user_a", 1), ("user_c", 1)]
        assert users["items"][1]["last_activity_at"] == iso(NOW - timedelta(hours=30))


# -- Labels --

def test_every_registered_tool_has_a_label():
    import tool.framework.registry as registry
    registry.register_builtin_tools(load_custom=False)
    document = lite.labels()
    unlabeled = sorted(tool_id for tool_id in registry._tools if lite.resolve_tool(tool_id, document)["source"] == "default")
    assert unlabeled == [], f"add these tools to trajectory/lite_labels.json: {unlabeled}"
    assert lite.resolve_tool("desktop_publish")["label"] == "发布到抖音（云电脑）"
    assert lite.resolve_tool("memory.remember") == {"label": "查阅记忆", "group": "memory", "args": [], "result": None,
                                                    "transparent": False, "source": "prefix"}
    assert lite.resolve_tool("mcp_anything")["source"] == "prefix"
    assert lite.resolve_tool("brand_new_tool") == {"label": "brand_new_tool", "group": None, "args": [], "result": None,
                                                   "transparent": False, "source": "default"}
    assert set(document["statuses"]) == set(turns.STATUSES)


def test_labels_follow_the_configured_file(tmp_path, monkeypatch):
    path = tmp_path / "labels.json"
    path.write_text('{"version": 7, "tools": {"x": {"label": "做 X"}}}', encoding="utf-8")
    monkeypatch.setenv("TRAJECTORY_LITE_LABELS_PATH", str(path))
    assert lite.labels()["version"] == 7 and lite.resolve_tool("x")["label"] == "做 X"
    monkeypatch.setenv("TRAJECTORY_LITE_LABELS_PATH", str(tmp_path / "missing.json"))
    assert lite.labels()["version"] == 0 and lite.resolve_tool("x")["source"] == "default"


def test_tool_counts_use_the_tool_id_not_the_result_title():
    rows = _base(status="completed", end_seq=9, finished=9) + [
        {**_record("tool:c1", "tool", 5, title="exit code: 0"), "tool_id": "bash"},
        {**_record("tool:c2", "tool", 6, title="Found 3 files"), "tool_id": "glob"},
        {**_record("tool:c3", "tool", 7, title="Found 1 files", status="failed", reason="boom"), "tool_id": "glob"},
        _record("tool:c4", "tool", 8, title="read")]  # no tool_id (fixture / pre-M1 rows): the title stands in
    derived = turns.derive(rows)
    assert derived["tool_counts"] == {"bash": {"total": 1, "failed": 0}, "glob": {"total": 2, "failed": 1}, "read": {"total": 1, "failed": 0}}
    assert turns.with_data(_record("tool:x", "tool", 1, title="exit code: 0"), {"data": {"tool": "bash"}})["tool_id"] == "bash"
    assert turns.with_data(_record("user:x", "user", 1), {"data": {"text": "hi", "attachments": [{"$media": {}}]}})["data"]["attachments"]
    assert "tool_id" not in turns.with_data(_record("tool:x", "tool", 1), None)


def test_the_main_agents_own_record_is_not_a_subtask():
    rows = _base(status="completed", end_seq=9, finished=9) + [
        _record("agent:main", "agent", 4, agent_id="agent_main", title="agent"),
        _record("agent:child", "agent", 5, agent_id="agent_child", title="排查登录态")]
    derived = turns.derive(rows)
    assert (derived["main_agent_id"], derived["agent_count"]) == ("agent_main", 1)


def test_classify_hides_policy_permissions_and_the_main_agent():
    document = lite.labels()
    auto = {**_record("permission:p1", "permission", 3), "duration_ms": 0}
    assert lite.classify(auto, document)["step_type"] == "hidden"
    waited = {**_record("permission:p2", "permission", 3), "duration_ms": 65_000}
    assert lite.classify(waited, document)["step_type"] == "permission"
    pending = {**_record("permission:p3", "permission", 3, status="waiting"), "duration_ms": None}
    assert lite.classify(pending, document)["step_type"] == "permission"
    main = _record("agent:main", "agent", 4, agent_id="agent_main")
    assert lite.classify(main, document, "agent_main")["step_type"] == "hidden"
    assert lite.classify(main, document, "agent_other")["step_type"] == "agent"
    tool = {**_record("tool:t", "tool", 5, title="exit code: 0"), "tool_id": "bash"}
    classified = lite.classify(tool, document)
    assert (classified["tool_id"], classified["label"], classified["group"]) == ("bash", "处理文件", "files")


# -- Credits and alerts through the business backend --

class FakeBackend:
    def __init__(self, *, credits=None, alert_error=None):
        self.credits = credits or {}
        self.usage_calls: list[list[dict]] = []
        self.alert_calls: list[list[dict]] = []
        self.alert_error = alert_error

    async def turn_usage(self, windows, *, breakdown=False):
        self.usage_calls.append(windows)
        answer = {"credits": {w["key"]: self.credits.get(w["key"]) for w in windows}}
        if breakdown:
            answer["breakdown"] = {w["key"]: [{"kind": "chat", "credits": self.credits[w["key"]], "count": 1}]
                                   for w in windows if self.credits.get(w["key"]) is not None}
        return answer

    async def turn_alerts(self, turns_):
        self.alert_calls.append(turns_)
        if self.alert_error is not None:
            raise self.alert_error
        return {"alerted": len(turns_), "admins": 1}

    async def close(self):
        return None


@pytest.fixture
def fake_backend():
    backend = FakeBackend()
    trajectory_auth.configure_backend(backend)
    yield backend
    trajectory_auth.configure_backend(None)


async def test_turn_lists_and_detail_carry_credits_from_the_backend(trace_db, blobs, fake_backend):
    fake_backend.credits = {"turn_a": "2.5", "user_p": "7"}
    trajectory_id, session_id, user_id = await _project_fixture(blobs)
    fake_backend.credits["user_" + user_id] = "7"
    fake_backend.credits[user_id] = "7"
    async with trace_session() as db:
        trajectory = await db.get(SessionTrajectory, trajectory_id)
        detail = await lite.get_turn(db, trajectory, "turn_a", at=NOW)
        listed = await lite.list_user_turns(db, user_id, at=NOW)
        users = await lite.list_users(db, at=NOW)
    assert detail["summary"]["credits"] == "2.5"
    assert detail["summary"]["credit_breakdown"] == [{"kind": "chat", "credits": "2.5", "count": 1}]
    assert listed["items"][0]["credits"] == "2.5" and "credit_breakdown" not in listed["items"][0]
    assert users["items"][0]["credits"] == "7"
    window = fake_backend.usage_calls[0][0]
    assert window["key"] == "turn_a" and window["session_id"] == session_id
    assert window["from_at"] < window["to_at"]
    user_window = fake_backend.usage_calls[-1][0]
    assert user_window["user_id"] == user_id and user_window["to_at"] == NOW.isoformat()


async def test_credits_stay_null_when_the_backend_is_unavailable(trace_db, blobs):
    trajectory_id, _, user_id = await _project_fixture(blobs)
    trajectory_auth.configure_backend(None)
    async with trace_session() as db:
        trajectory = await db.get(SessionTrajectory, trajectory_id)
        assert (await lite.get_turn(db, trajectory, "turn_a", at=NOW))["summary"]["credits"] is None
        assert (await lite.list_user_turns(db, user_id, at=NOW))["items"][0]["credits"] is None


def test_usage_window_covers_the_turn_with_slack_and_open_turns_until_now():
    row = TrajectoryTurnSummary(started_at=NOW - timedelta(minutes=10), finished_at=NOW - timedelta(minutes=5),
                                last_activity_at=NOW - timedelta(minutes=5), status="completed")
    start, end = turns.usage_window(row, at=NOW)
    assert start == (NOW - timedelta(minutes=10, seconds=5)).isoformat()
    assert end == (NOW - timedelta(minutes=4)).isoformat()
    open_row = TrajectoryTurnSummary(started_at=NOW - timedelta(minutes=10), finished_at=None,
                                     last_activity_at=NOW - timedelta(minutes=8), status="running")
    assert turns.usage_window(open_row, at=NOW)[1] == (NOW + timedelta(seconds=60)).isoformat()


async def test_failed_turns_are_announced_once_oldest_first(trace_db, fake_backend):
    await _seed_users()
    async with trace_session() as db:
        sent = await turns.deliver_alerts(db, fake_backend, at=NOW)
    assert sent == 1
    (batch,) = fake_backend.alert_calls
    assert [item["turn_id"] for item in batch] == ["a1"]
    assert batch[0] == {"turn_id": "a1", "session_id": "s_a1", "user_id": "user_a", "workspace_id": "ws_a",
                        "username": "张店长", "session_title": "国庆视频", "reason": None,
                        "started_at": (NOW - timedelta(hours=1)).isoformat()}
    async with trace_session() as db:
        row = await db.get(TrajectoryTurnSummary, ("t_a1", "a1"))
        assert row.alerted_at is not None
        # Nothing left: the next pass sends nothing, and a refresh keeps the stamp.
        assert await turns.deliver_alerts(db, fake_backend, at=NOW) == 0
        trajectory = await db.get(SessionTrajectory, "t_a1")
        await turns.refresh(db, trajectory, ["a1"])
        row = await db.get(TrajectoryTurnSummary, ("t_a1", "a1"))
        assert row.alerted_at is not None


async def test_alert_delivery_stamps_on_refusal_but_retries_on_transport_failure(trace_db):
    import httpx
    await _seed_users()
    refused = FakeBackend(alert_error=httpx.HTTPStatusError("refused", request=httpx.Request("POST", "http://b"),
                                                            response=httpx.Response(422)))
    async with trace_session() as db:
        assert await turns.deliver_alerts(db, refused, at=NOW) == 1
        assert (await db.get(TrajectoryTurnSummary, ("t_a1", "a1"))).alerted_at is not None
    await _seed_turn("t_a1", "s_a1", "user_a", "a9", started=3, status="failed", preview="再试")
    down = FakeBackend(alert_error=httpx.ConnectError("down"))
    async with trace_session() as db:
        with pytest.raises(httpx.ConnectError):
            await turns.deliver_alerts(db, down, at=NOW)
    async with trace_session() as db:
        assert (await db.get(TrajectoryTurnSummary, ("t_a1", "a9"))).alerted_at is None


def test_the_alert_link_kind_is_allow_listed():
    from notifications.inbox import validate_link
    link = {"kind": "admin_trajectory_turn", "userId": "u", "sessionId": "s", "turnId": "t"}
    assert validate_link(link) == link
    with pytest.raises(ValueError):
        validate_link({"kind": "admin_trajectory_turn", "userId": "u"})


# -- Generation prompts and session replay (§15) --

def _tool_data(tool, **arguments):
    return {"data": {"tool": tool, "effective_arguments": arguments, "output": "ok"}}


def test_media_prompt_keeps_only_requests_that_reach_a_generation_model():
    record = _record("tool:v1", "tool", 5, title="exit code: 0", agent_id="agent_video")
    long_prompt = "镜头一：" + "店门口推进，暖光。" * 400
    video = lite.media_prompt(record, _tool_data(
        "video_generate", action="submit", prompt=long_prompt, model="", resolution="1080p", duration=8, seed=0,
        generate_audio=False, shot=2, ratio=None, input_assets=[{"asset_id": "ast_1", "role": "first_frame"}]))
    assert video["prompt"] == long_prompt and video["medium"] == "video" and video["shot"] == 2
    # Unset schema fields (empty model, seed 0, no ratio) are left out; an explicit False is kept.
    assert video["settings"] == {"resolution": "1080p", "duration": 8, "generate_audio": False}
    assert video["inputs"] == [{"asset_id": "ast_1", "role": "first_frame"}] and video["agent_id"] == "agent_video"
    for action in ("validate", "status", "wait"):
        assert lite.media_prompt(record, _tool_data("video_generate", action=action, prompt="x")) is None
    image = lite.media_prompt(record, _tool_data("image_gen", prompt="一张海报", n=2, input_images=["ast_2"],
                                                 mask_image="ast_3"))
    assert image["medium"] == "image" and image["settings"] == {"n": 2}
    assert image["inputs"] == [{"asset_id": "ast_2", "role": None}, {"asset_id": "ast_3", "role": "mask"}]
    assert lite.media_prompt(record, _tool_data("bash", prompt="ls")) is None
    assert lite.media_prompt(_record("user:m1", "user", 1), _tool_data("image_gen", prompt="x")) is None


def test_replay_artifacts_carry_what_the_conversation_needs_to_show_the_file():
    row = {**_record("artifact:asset_1", "artifact", 9, title="成片.mp4"), "agent_id": "agent_main"}
    data = {"data": {"name": "成片.mp4", "role": "result", "media_type": "video/mp4", "size_bytes": 1234,
                     "source_asset_id": "asset_1", "availability": "available",
                     "payload": {"payload_id": "pld_1", "media_type": "video/mp4", "size_bytes": 1234,
                                 "availability": "available"}}}
    (event,) = lite.replay_events([(row, data)], "agent_main")
    assert (event["type"], event["title"], event["name"], event["role"]) == ("artifact", "成片.mp4", "成片.mp4", "result")
    assert (event["media_type"], event["size_bytes"], event["payload_id"]) == ("video/mp4", 1234, "pld_1")
    assert event["availability"] == "available" and event["linkable"] is True
    # An artifact without recorded content still replays, as a name only.
    (bare,) = lite.replay_events([(row, None)], "agent_main")
    assert bare["payload_id"] is None and bare["linkable"] is False and bare["media_type"] is None


def test_replay_events_follow_what_the_person_saw():
    rows = [
        (_record("user:m1", "user", 1, status="accepted", preview="发视频"), {"data": {"text": "帮我发一条国庆视频"}}),
        (_record("user:m0", "user", 1, status="rejected", preview="重复"), {"data": {"text": "重复"}}),
        (_record("assistant:r1", "assistant", 2), {"blocks": [{"type": "reasoning", "text": "想想"},
                                                              {"type": "text", "text": "好的，"},
                                                              {"type": "text", "text": "先出方案"}]}),
        (_record("assistant:r2", "assistant", 3, agent_id="agent_video"), {"blocks": [{"type": "text", "text": "子任务"}]}),
        (_record("assistant:r3", "assistant", 4), {"blocks": [{"type": "reasoning", "text": "只有思考"}]}),
        (_record("tool:v1", "tool", 5, agent_id="agent_video"), _tool_data("video_generate", action="submit", prompt="镜头")),
        (_record("question:q1", "question", 6), {"data": {"questions": [{"question": "用哪个？"}], "answers": ["A"]}}),
        (_record("artifact:a1", "artifact", 7, title="成片.mp4"), {}),
        (_record("assistant:r4", "assistant", 8, status="failed", reason="overloaded"), {"blocks": []}),
    ]
    events = lite._finish_events(lite.replay_events(list(reversed(rows)), "agent_main"))
    assert [event["type"] for event in events] == ["user", "reply", "media_prompt", "question", "artifact", "reply"]
    assert events[0]["text"] == "帮我发一条国庆视频" and events[1]["text"] == "好的，先出方案"
    assert events[2]["prompt"] == "镜头" and events[2]["agent_id"] == "agent_video"
    assert events[3]["answers"] == ["A"] and events[4]["title"] == "成片.mp4"
    assert (events[5]["text"], events[5]["status"], events[5]["status_reason"]) == (None, "failed", "overloaded")
    assert lite._finish_reply("长" * (lite.REPLAY_TEXT_CHARS + 5)).endswith("…")


async def _add_video_record(trajectory_id, turn_id="turn_a", seq=20):
    summary = _record("tool:video_x", "tool", seq, turn_id=turn_id, agent_id="agent_a")
    async with trace_session() as db:
        db.add(TrajectoryRecord(trajectory_id=trajectory_id, record_id=summary["record_id"], kind="tool",
                                status="completed", agent_id="agent_a", turn_id=turn_id, start_seq=seq, end_seq=seq,
                                applied_seq=seq, projector_version=1, summary=summary, search_doc="video_generate",
                                data={**summary, **_tool_data("video_generate", action="submit", prompt="完整提示词",
                                                              resolution="720p")}))


async def test_replay_carries_the_session_totals(trace_db, blobs, fake_backend):
    trajectory_id, session_id, _ = await _project_fixture(blobs)
    fake_backend.credits = {"turn_a": "2.5", f"session:{session_id}": "9"}
    async with trace_session() as db:
        trajectory = await db.get(SessionTrajectory, trajectory_id)
        replay = await lite.session_replay(db, trajectory, at=NOW)
    assert replay["items"][0]["summary"]["credits"] == "2.5"
    assert replay["session"]["credits"] == "9" and replay["session"]["failed_turns"] == 0
    whole = fake_backend.usage_calls[0][-1]
    assert whole["key"] == f"session:{session_id}" and whole["session_id"] == session_id
    assert whole["from_at"] <= fake_backend.usage_calls[0][0]["from_at"] and whole["to_at"] > NOW.isoformat()


async def test_turn_detail_and_replay_carry_the_full_prompt(trace_db, blobs):
    trajectory_id, session_id, _ = await _project_fixture(blobs)
    await _add_video_record(trajectory_id)
    async with trace_session() as db:
        trajectory = await db.get(SessionTrajectory, trajectory_id)
        detail = await lite.get_turn(db, trajectory, "turn_a", at=NOW)
        replay = await lite.session_replay(db, trajectory, at=NOW)
    assert detail["summary"]["credit_breakdown"] is None and replay["session"]["credits"] is None
    assert [(item["record_id"], item["prompt"], item["settings"]) for item in detail["media_prompts"]] == [
        ("tool:video_x", "完整提示词", {"resolution": "720p"})]
    assert replay["session"]["title"] == "日志排查" and replay["session"]["session_id"] == session_id
    assert replay["total_turns"] == 1 and not replay["has_more"] and replay["next_cursor"] is None
    (item,) = replay["items"]
    assert item["summary"]["turn_id"] == "turn_a"
    kinds = [event["type"] for event in item["events"]]
    assert kinds[0] == "user" and item["events"][0]["text"] == "检查日志"
    assert "media_prompt" in kinds and "question" in kinds
    replies = [event["text"] for event in item["events"] if event["type"] == "reply"]
    assert "我来读取" in replies and "完成" not in replies  # the sub-agent's reply never reached the person


async def test_replay_pages_oldest_first(trace_db, blobs):
    trajectory_id, session_id, user_id = await _project_fixture(blobs)
    async with trace_session() as db:
        trajectory = await db.get(SessionTrajectory, trajectory_id)
        first = trajectory.started_at
    for index, turn_id in enumerate(("turn_b", "turn_c"), start=1):
        await _seed_turn(trajectory_id, session_id, user_id, turn_id, started=0, preview=turn_id)
        async with trace_session() as db:
            await db.execute(update(TrajectoryTurnSummary).where(TrajectoryTurnSummary.turn_id == turn_id)
                             .values(started_at=NOW + timedelta(minutes=index)))
    async with trace_session() as db:
        trajectory = await db.get(SessionTrajectory, trajectory_id)
        page = await lite.session_replay(db, trajectory, limit=2, at=NOW)
        rest = await lite.session_replay(db, trajectory, cursor=page["next_cursor"], limit=2, at=NOW)
        with pytest.raises(TrajectoryError):
            other = await db.get(SessionTrajectory, trajectory_id)
            await lite.session_replay(db, other, cursor="not-a-cursor", limit=2)
    assert first is not None
    assert [item["summary"]["turn_id"] for item in page["items"]] == ["turn_a", "turn_b"] and page["has_more"]
    assert [item["summary"]["turn_id"] for item in rest["items"]] == ["turn_c"] and not rest["has_more"]
    assert page["total_turns"] == rest["total_turns"] == 3
    assert rest["items"][0]["events"] == []  # a summary without stored records replays as no events
