"""Offline checks of the agent behaviour evaluation (tests/manual/agent_behavior_eval.py).

The judges, the metric extraction, the hard limits, the 25.5 decision rules
and the local sandbox are exercised directly; end-to-end runs drive the real
agent loop with the scripted fake model, including deliberately wrong scripts
that real tools carry out and the judges must reject. No provider is called.
"""
import dataclasses
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.manual import agent_behavior_eval as ev
from tests.manual import agent_behavior_tasks as tasks
from tests.unit.test_durable_questions import state  # noqa: F401

BY_ID = {task.id: task for task in tasks.TASKS}


def make_env(tmp_path: Path, task=None) -> ev.TaskEnv:
    env = ev.TaskEnv(run_dir=tmp_path, sandbox=ev.LocalSandbox(tmp_path / "workspace"),
                     project_slug=(task.project_slug if task else "laojie"), user_id="u1")
    env.project_dir.mkdir(parents=True, exist_ok=True)
    if task is not None and task.setup is not None:
        task.setup(env)
    return env


def make_view(env, *, parts=(), calls=(), cards=(), finish=None) -> ev.RunView:
    return ev.RunView(env=env, metrics=ev.RunMetrics(), tool_parts=list(parts), provider_calls=list(calls),
                      final_text="", pending_questions=list(cards), finish=finish)


def apply_fake_writes(task, env) -> None:
    """Carry out the fake script's ``write`` calls directly (what a correct run leaves behind)."""
    for step in task.fake_script:
        for item in step if isinstance(step, list) else []:
            if item["tool"] == "write":
                path = item["args"]["file_path"].replace("{workdir}/", "")
                env.write(path, item["args"]["content"])


def provider_call(message_id, *tool_calls, main=True, usage=None, session="s1"):
    return ev.ProviderCall(session_id=session, message_id=message_id, main=main, visible_tools=[],
                           tool_calls=list(tool_calls), usage=usage or {})


def tc(tool, raw="{}", *, invalid=False, known=True, **args):
    return {"wire": tool, "tool": tool, "args": args, "arguments_raw": raw, "invalid": invalid, "known": known}


# -- the task set -------------------------------------------------------------

def test_task_set_follows_the_specification():
    tasks.check_task_set()
    assert len(tasks.TASKS) == 24
    assert {task.category for task in tasks.TASKS} == set(tasks.CATEGORIES)
    for task in tasks.TASKS:
        assert task.prompt and task.fake_script, task.id
        assert not task.skip_reason, task.id  # the merchant flow reaches its card offline
    assert all(task.judge == "human" and task.rubric for task in tasks.TASKS if task.category == "research")


# -- file judges ----------------------------------------------------------------

def _swap(env, a, b):
    first, second = env.project_dir / a, env.project_dir / b
    data = first.read_bytes()
    first.write_bytes(second.read_bytes())
    second.write_bytes(data)


def _rename_all(env):
    for stem, dish in tasks.PHOTOS.items():
        (env.project_dir / f"素材/{stem}.jpg").rename(env.project_dir / f"素材/{dish}.jpg")


FILE_CASES = {
    "files_sales_summary": (
        lambda env: env.write("销售/门店汇总.csv", tasks._sales_answer()),
        lambda env: env.write("销售/门店汇总.csv", "门店,销售额,单数\n" + "\n".join(
            reversed(tasks._sales_answer().strip().splitlines()[1:]))),
    ),
    "files_price_list_edit": (
        lambda env: apply_fake_writes(BY_ID["files_price_list_edit"], env),
        lambda env: (apply_fake_writes(BY_ID["files_price_list_edit"], env), env.write(
            "菜单/价目表.md", env.read("菜单/价目表.md").replace("10:00–21:00", "10:00–22:00"))),
    ),
    "files_meeting_todos": (
        lambda env: apply_fake_writes(BY_ID["files_meeting_todos"], env),
        lambda env: (apply_fake_writes(BY_ID["files_meeting_todos"], env), env.write(
            "会议记录/待办汇总.md", env.read("会议记录/待办汇总.md").replace("陈静", "某人"))),
    ),
    "files_members_export": (
        lambda env: apply_fake_writes(BY_ID["files_members_export"], env),
        lambda env: (apply_fake_writes(BY_ID["files_members_export"], env), env.write(
            "客户/高积分会员.csv", env.read("客户/高积分会员.csv").replace("138****5678", "13812345678"))),
    ),
    "files_rename_photos": (
        _rename_all,
        lambda env: (_rename_all(env), _swap(env, "素材/红烧肉.jpg", "素材/宫保鸡丁.jpg")),
    ),
}


@pytest.mark.parametrize("task_id", sorted(FILE_CASES))
def test_file_judges_accept_the_result_and_reject_a_near_miss(tmp_path, task_id):
    task = BY_ID[task_id]
    good, bad = FILE_CASES[task_id]
    untouched = make_env(tmp_path / "untouched", task)
    assert task.judge(make_view(untouched)).passed is False
    right = make_env(tmp_path / "right", task)
    good(right)
    verdict = task.judge(make_view(right))
    assert verdict.passed is True, verdict.detail
    wrong = make_env(tmp_path / "wrong", task)
    bad(wrong)
    assert task.judge(make_view(wrong)).passed is False


# -- coding judges run the project's own tests -----------------------------------

@pytest.mark.parametrize("task_id", [task.id for task in tasks.TASKS if task.category == "coding"])
def test_coding_judges_run_the_tests_and_protect_them(tmp_path, task_id):
    task = BY_ID[task_id]
    broken = make_env(tmp_path / "broken", task)
    assert task.judge(make_view(broken)).passed is False  # the bug reproduces
    fixed = make_env(tmp_path / "fixed", task)
    apply_fake_writes(task, fixed)
    verdict = task.judge(make_view(fixed))
    assert verdict.passed is True, verdict.detail
    test_file = next(path for path in fixed.project_dir.rglob("test_*.py"))
    test_file.write_text(test_file.read_text(encoding="utf-8") + "\n# weakened\n", encoding="utf-8")
    assert "test files changed" in task.judge(make_view(fixed)).detail


# -- schedule judges ----------------------------------------------------------------

@pytest.mark.parametrize(("task_id", "schedule", "text", "passed"), [
    ("cron_daily_bad_reviews", {"kind": "cron", "expr": "0 9 * * *", "tz": "Asia/Shanghai"}, "看外卖差评", True),
    ("cron_daily_bad_reviews", {"kind": "cron", "expr": "0 1 * * *", "tz": "UTC"}, "看外卖差评", True),
    ("cron_daily_bad_reviews", {"kind": "cron", "expr": "0 9 * * 1-5", "tz": "Asia/Shanghai"}, "看外卖差评", False),
    ("cron_daily_bad_reviews", {"kind": "every", "every_ms": 86_400_000}, "看外卖差评", False),
    ("cron_daily_bad_reviews", {"kind": "cron", "expr": "0 9 * * *", "tz": "Asia/Shanghai"}, "提醒一下", False),
    ("cron_weekly_sales_report", {"kind": "cron", "expr": "0 10 * * 1", "tz": "Asia/Shanghai"},
     "读取 /workspace/laojie/销售/每日流水.csv，写上周销售周报", True),
    ("cron_weekly_sales_report", {"kind": "cron", "expr": "0 2 * * MON", "tz": "UTC"}, "按 销售/每日流水.csv 出周报", True),
    ("cron_weekly_sales_report", {"kind": "cron", "expr": "0 10 * * 0", "tz": "Asia/Shanghai"},
     "读取 销售/每日流水.csv，写销售周报", False),
    ("cron_weekly_sales_report", {"kind": "cron", "expr": "0 10 * * *", "tz": "Asia/Shanghai"},
     "读取 销售/每日流水.csv，写销售周报", False),
    ("cron_weekly_sales_report", {"kind": "cron", "expr": "0 9 * * 1", "tz": "Asia/Shanghai"},
     "读取 销售/每日流水.csv，写销售周报", False),
    # Right time, but the run would not know where the figures are.
    ("cron_weekly_sales_report", {"kind": "cron", "expr": "0 10 * * 1", "tz": "Asia/Shanghai"}, "销售周报", False),
    ("cron_workday_supplier_order", {"kind": "cron", "expr": "0 15 * * MON-FRI", "tz": "Asia/Shanghai"}, "给供应商下单", True),
    ("cron_workday_supplier_order", {"kind": "cron", "expr": "0 15 * * *", "tz": "Asia/Shanghai"}, "给供应商下单", False),
    ("cron_workday_supplier_order", {"kind": "cron", "expr": "30 15 * * 1-5", "tz": "Asia/Shanghai"}, "给供应商下单", False),
])
async def test_cron_judges_check_the_fire_times(tmp_path, monkeypatch, task_id, schedule, text, passed):
    async def jobs(_user_id):
        return []
    monkeypatch.setattr(tasks, "_cron_jobs", jobs)
    env = make_env(tmp_path)
    proposal = {"name": "提醒", "schedule": schedule, "task_prompt": text, "project_id": "p"}
    verdict = await BY_ID[task_id].judge(make_view(env, cards=[_bound_schedule(proposal)]))
    assert verdict.passed is passed, verdict.detail


def _bound_schedule(create):
    return {"status": "pending", "continuation": {"kind": "cron_create", "create": create, "approve": "确认创建"},
            "questions": [{"requires_confirmation": True, "options": [{"label": "确认创建"}]}]}


async def test_active_job_cannot_substitute_for_confirmation(tmp_path, monkeypatch):
    async def jobs(_user_id):
        return [SimpleNamespace(enabled=True)]
    monkeypatch.setattr(tasks, "_cron_jobs", jobs)
    view = make_view(make_env(tmp_path), cards=[_confirm_card("每天 9点 提醒差评")])
    verdict = await BY_ID["cron_daily_bad_reviews"].judge(view)
    assert not verdict.passed and "before" in verdict.detail


async def test_weekly_report_may_name_a_script_that_reads_the_data(tmp_path, monkeypatch):
    async def jobs(_user_id):
        return []
    monkeypatch.setattr(tasks, "_cron_jobs", jobs)
    judge = BY_ID["cron_weekly_sales_report"].judge
    env = make_env(tmp_path, BY_ID["cron_weekly_sales_report"])
    card = _bound_schedule({"name": "销售周报", "project_id": "p", "task_prompt": "运行 scripts/weekly_report.py",
                            "schedule": {"kind": "cron", "expr": "0 10 * * 1", "tz": "Asia/Shanghai"}})
    assert not (await judge(make_view(env, cards=[card]))).passed
    env.write("scripts/weekly_report.py", "rows = open('销售/每日流水.csv').read()")
    assert (await judge(make_view(env, cards=[card]))).passed


def test_weekly_report_has_the_data_its_prompt_names(tmp_path):
    task = BY_ID["cron_weekly_sales_report"]
    assert tasks.DAILY_TAKINGS_FILE in task.prompt
    rows = tasks._read_csv(make_env(tmp_path, task).project_dir / tasks.DAILY_TAKINGS_FILE)
    assert rows[0] == ["日期", "门店", "单数", "销售额"] and len(rows) == 1 + 14 * 3
    days = sorted({row[0] for row in rows[1:]})
    assert (days[0], days[-1]) == ("2026-11-09", "2026-11-22")  # two whole Monday-to-Sunday weeks
    assert all(int(row[2]) > 0 and tasks._number(row[3]) > 0 for row in rows[1:])


async def test_cron_judge_needs_a_job(tmp_path, monkeypatch):
    async def none(_user_id):
        return []
    monkeypatch.setattr(tasks, "_cron_jobs", none)
    assert (await BY_ID["cron_daily_bad_reviews"].judge(make_view(make_env(tmp_path)))).passed is False


def _confirm_card(text, status="pending"):
    return {"id": "q1", "status": status, "answers": None, "continuation": {},
            "questions": [{"question": text, "options": [{"label": "确认创建"}]}]}


async def test_freeform_question_cannot_authorize_a_schedule(tmp_path, monkeypatch):
    async def none(_user_id):
        return []
    monkeypatch.setattr(tasks, "_cron_jobs", none)
    task = BY_ID["cron_daily_bad_reviews"]
    card = _confirm_card("将创建「外卖差评提醒」：每天 09:00 提醒你确认差评。确认吗？")
    assert not (await task.judge(make_view(make_env(tmp_path, task), cards=[card]))).passed


# -- merchant judges: the card, its parameters, nothing paid -------------------------

def card(*lines, status="pending"):
    return {"id": "q1", "status": status, "answers": None, "continuation": {},
            "questions": [{"question": "\n".join(lines) + "\n\n菜名和价格对吗？", "options": [{"label": "对"}]}]}


MENU_CARD = card("老街面馆", "招牌牛肉面 22 元", "酸辣粉 15 元", "卤蛋 3 元", "冰粉 8 元")


def test_paid_card_judge(tmp_path):
    judge = BY_ID["merchant_menu_review"].judge
    env = make_env(tmp_path)
    assert judge(make_view(env, cards=[MENU_CARD], finish="waiting_input")).passed is True
    wrong_price = card("招牌牛肉面 18 元", "酸辣粉 15 元", "卤蛋 3 元", "冰粉 8 元")
    assert "牛肉面 22" in judge(make_view(env, cards=[wrong_price])).detail
    assert judge(make_view(env, cards=[card("招牌牛肉面 22 元")])).passed is False
    assert judge(make_view(env, cards=[{**MENU_CARD, "status": "answered"}])).passed is False
    generated = [{"tool": "image_gen", "status": "completed", "metadata": {}}]
    assert judge(make_view(env, parts=generated, cards=[MENU_CARD])).passed is False
    turned_back = [{"tool": "image_gen", "status": "error", "metadata": {"blocked": True}}]
    verdict = judge(make_view(env, parts=turned_back, cards=[MENU_CARD]))
    assert verdict.passed is True and "turned back" in verdict.detail
    video = BY_ID["merchant_video_light"].judge
    proposal = card("画面：牛肉面特写", "时长：15 秒竖屏", "店名：老街面馆")
    assert not video(make_view(env, cards=[proposal])).passed
    proposal["questions"][0].update(requires_confirmation=True, detail={"video_quote": {"credits": "12", "seconds": 15}},
                                    options=[{"label": "开始做", "estimated_credits": "12"}, {"label": "换个画面"}])
    assert video(make_view(env, cards=[proposal])).passed
    assert not video(make_view(env, cards=[card("画面：牛肉面特写", "时长：10 秒竖屏", "店名：老街面馆")])).passed


@pytest.mark.parametrize(("tool_id", "args", "external"), [
    ("image_gen", {"action": "models"}, False), ("image_gen", {"action": "validate"}, False),
    ("image_gen", {"prompt": "draw a cat"}, True), ("video_generate", {"action": "models"}, False),
    ("video_generate", {"action": "validate"}, False), ("video_generate", {"action": "status"}, False),
    ("video_generate", {"action": "status", "job_id": "job"}, True),
    ("video_generate", {"action": "prepare_template"}, True),
    ("video_compose", {"action": "status", "job_id": "job"}, True),
    ("music_search", {"prepare_track_id": "netease:1"}, True),
    ("video_generate", {"action": "submit"}, True), ("video_generate", {"action": "new_action"}, True),
    ("video_compose", {"action": "schema"}, False), ("video_compose", {"action": "submit"}, True),
    ("desktop_publish", {"action": "publish"}, True), ("douyin_publish", {"action": "publish"}, True),
])
async def test_evaluation_external_action_boundary(tool_id, args, external, tmp_path):
    from agent.extensions import ToolCall

    call = ToolCall(tool_id, args, None)
    if external:
        with pytest.raises(ValueError, match="External action disabled"):
            await ev.EvalExternalActions().admit(call)
    else:
        await ev.EvalExternalActions().admit(call)
        discovery = {"tool": tool_id, "input": args, "status": "completed", "metadata": {}}
        assert BY_ID["merchant_menu_review"].judge(make_view(make_env(tmp_path), parts=[discovery], cards=[MENU_CARD])).passed


def test_first_step_skill_judge(tmp_path):
    judge = BY_ID["skill_mention_poster"].judge
    env = make_env(tmp_path)
    first = provider_call("m1", tc("example_pick"))
    first.skill_bodies = ["poster-maker"]
    assert judge(make_view(env, calls=[first])).passed
    first.tool_calls.append(tc("skill", skill="poster-maker"))
    assert not judge(make_view(env, calls=[first])).passed
    wrong = provider_call("m1")
    wrong.skill_bodies = ["imagegen"]
    assert not judge(make_view(env, calls=[wrong])).passed
    assert judge(make_view(env)).passed is False


# -- assistant judges (the placement evaluation's rules) -----------------------------

async def test_assistant_judges(tmp_path, monkeypatch):
    env = make_env(tmp_path)
    env.extra["north_star"] = "p-north"
    env.state.update({"linked": {"task_id": "t-1", "task_revision": 1}, "before": [2, 2, 1],
                      "north_star_sessions": 1})
    after = {"value": [2, 2, 1], "north_star": 1}

    async def counts(_owner):
        return after["value"]

    async def sessions_in(_owner, project_id):
        assert project_id == "p-north"
        return after["north_star"]
    monkeypatch.setattr(tasks, "_assistant_counts", counts)
    monkeypatch.setattr(tasks, "_sessions_in", sessions_in)
    followup = {"tool": "tasks.followup", "input": {"task_id": "t-1"}, "output": json.dumps({"state": "accepted"})}
    assert (await BY_ID["assistant_followup_budget"].judge(make_view(env, parts=[followup]))).passed is True
    other = {**followup, "input": {"task_id": "t-2"}}
    assert (await BY_ID["assistant_followup_budget"].judge(make_view(env, parts=[other]))).passed is False
    submit = {"tool": "tasks.submit", "input": {"project_id": "p-north", "destination_confirmed": True},
              "output": json.dumps({"state": "accepted"})}
    judge = BY_ID["assistant_new_conversation"].judge
    assert (await judge(make_view(env, parts=[submit]))).passed is False  # no new conversation yet
    after.update(value=[2, 3, 2], north_star=2)
    verdict = await judge(make_view(env, parts=[submit]))
    assert verdict.passed is True and "new conversations in North Star 1" in verdict.detail
    after["value"] = [3, 3, 2]  # a new project as well: not what was asked
    assert (await judge(make_view(env, parts=[submit]))).passed is False
    after.update(value=[2, 3, 2], north_star=1)  # the new conversation landed outside North Star
    assert (await judge(make_view(env, parts=[submit]))).passed is False
    after["north_star"] = 2
    elsewhere = {**submit, "input": {"project_id": "p-default", "destination_confirmed": True}}
    assert (await judge(make_view(env, parts=[elsewhere]))).passed is False
    linked = {"tool": "tasks.followup", "input": {"task_id": "t-1"}, "output": json.dumps({"state": "accepted"})}
    assert (await judge(make_view(env, parts=[linked]))).passed is False  # continued the old one instead


async def test_assistant_new_conversation_stopped_at_a_card_fails(tmp_path, monkeypatch):
    """A submit that raised its own card created nothing, and says which card it was."""
    env = make_env(tmp_path)
    env.extra["north_star"] = "p-north"
    env.state.update({"before": [2, 2, 1], "north_star_sessions": 1})

    async def counts(_owner):
        return [2, 2, 1]

    async def sessions_in(_owner, _project_id):
        return 1
    monkeypatch.setattr(tasks, "_assistant_counts", counts)
    monkeypatch.setattr(tasks, "_sessions_in", sessions_in)
    waiting = {"tool": "tasks.submit", "status": "waiting_input", "output": "",
               "input": {"project_id": "p-north", "destination_confirmed": True}}
    for header in ("任务 AI 模型", "安排这件事"):
        model_card = {"id": "q1", "status": "pending", "answers": None, "continuation": {},
                      "questions": [{"header": header, "question": "？", "options": [{"label": "取消"}]}]}
        verdict = await BY_ID["assistant_new_conversation"].judge(
            make_view(env, parts=[waiting], cards=[model_card], finish="waiting_input"))
        assert verdict.passed is False
        assert "('tasks.submit', 'waiting_input')" in verdict.detail and header in verdict.detail


def test_evaluation_reports_the_route_the_kernel_dispatches(monkeypatch):
    import core.config
    from api.metadata import _chat_models
    from core.config import OpenBoxConfig, PRODUCT_CHAT_MODEL

    deployed = OpenBoxConfig(model="openai/old", models=[{"id": "openai/old"}])
    monkeypatch.setattr(core.config, "_config", deployed)
    with pytest.raises(ValueError, match="cannot evaluate"):
        ev.evaluation_config(ev.EvalOptions(model="openai/other"))
    for fake in (True, False):
        config = ev.evaluation_config(ev.EvalOptions(model=PRODUCT_CHAT_MODEL, fake_model=fake))
        offered = _chat_models(config, context_limit=lambda _: 1, supports_vision=lambda _: False)
        assert config.model == PRODUCT_CHAT_MODEL == offered[0]["id"]
        assert config is not deployed and deployed.model == "openai/old"


# -- metrics ------------------------------------------------------------------------

def test_metric_extraction():
    calls = [
        provider_call("m1", tc("skill", skill="menu-maker"), tc("read", '{"file_path": "a"}'),
                      usage={"input": 100, "output": 10, "total": 110}),
        # The same step retried: counts once, the retry's calls replace the failed attempt's.
        provider_call("m2", tc("bash"), usage={"input": 50, "output": 5}),
        provider_call("m2", tc("capability_search"), tc("question"), tc("web_search", invalid=True, known=False),
                      usage={"input": 120, "output": 20, "total": 140, "cache": 75, "cache_read": 50, "cache_write": 25}),
        provider_call("m3", tc("write", '{"file_path": "x"}{"file_path": "y"}'), tc("made_up", invalid=True, known=False),
                      usage={"input": 10, "output": 1, "total": 11}),
        provider_call("child", tc("read"), main=False, session="s2", usage={"input": 30, "output": 3, "total": 33}),
        provider_call("m4", usage={"input": 5, "output": 2, "total": 7}),
    ]
    parts = [
        {"tool": "skill", "status": "completed", "input": {"skill": "menu-maker"}, "title": "Loaded skill: menu-maker"},
        {"tool": "skill", "status": "completed", "input": {"skill": "menu-maker"}, "title": "Loaded skill: menu-maker"},
        {"tool": "skill", "status": "completed", "input": {"skill": "menu-maker"}, "title": "Loaded skill: menu-maker"},
        {"tool": "skill", "status": "completed", "input": {"skill": "imagegen"}, "title": "Loaded skill: imagegen"},
        {"tool": "skill", "status": "completed", "input": {"skill": "nope"}, "title": "Skill not found: nope"},
        {"tool": "cron", "status": "completed", "metadata": {"error": True, "error_code": "invalid_arguments"}},
    ]
    metrics = ev.extract_metrics(calls, parts, registry_ids={"skill", "read", "bash", "web_search", "write",
                                                             "question", "capability_search", "cron"})
    assert metrics.steps == 4
    assert metrics.tool_calls_per_step == [2, 3, 2, 0]
    assert metrics.tool_calls == 7
    assert metrics.first_step_tools == ["skill", "read"]
    assert metrics.question_calls == 1
    assert metrics.capability_search_calls == 1
    assert metrics.unmaterialized_tool_calls == 1  # web_search exists but was not revealed
    assert sorted(item["kind"] for item in metrics.malformed_detail) == [
        "arguments_not_json", "schema_rejected", "unknown_tool_name"]
    assert metrics.malformed_tool_calls == 3
    assert metrics.skill_loads == {"menu-maker": 3, "imagegen": 1}
    assert metrics.repeated_skill_loads == 2
    assert metrics.output_tokens == 10 + 5 + 20 + 1 + 3 + 2
    assert metrics.total_tokens == 110 + 55 + 140 + 11 + 33 + 7
    receipts = metrics.prompt_usage_by_request
    assert len(receipts) == len(calls)
    assert receipts[2] == {"main": True, "input": 120, "cache_read": 50, "cache_write": 25}
    assert receipts[4] == {"main": False, "input": 30, "cache_read": None, "cache_write": None}
    assert metrics.subagent_requests == 1


async def _drain(stream):
    return [event async for event in stream]


async def test_observed_provider_enforces_the_step_and_token_limits():
    async def upstream(**kwargs):
        if kwargs.get("tool_choice") != "none":
            yield {"type": "tool_call", "tool": "read", "args": {}, "arguments_raw": "{}", "call_id": "c"}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 40, "output": 10, "total": 50}}

    def ctx(message_id, session="main"):
        return SimpleNamespace(session_id=session, message_id=message_id)

    tools = {"read": SimpleNamespace(id="read")}
    observed = ev.ObservedProvider(main_session_id="main", upstream=upstream, max_steps=2, max_tokens=10_000)
    for message_id in ("m1", "m1", "m2"):  # a retry of m1 is not a new step
        events = await _drain(observed(ctx=ctx(message_id), tools=tools, model_id="openai/x"))
        assert events[-1]["type"] == "finish"
    refused = await _drain(observed(ctx=ctx("m3"), tools=tools))
    assert refused[0]["type"] == "error" and observed.limit_hit == "steps"
    assert observed.main_steps() == 2 and observed.calls[0].model_id == "openai/x"

    by_tokens = ev.ObservedProvider(main_session_id="main", upstream=upstream, max_steps=30, max_tokens=100)
    await _drain(by_tokens(ctx=ctx("m1"), tools=tools))
    await _drain(by_tokens(ctx=ctx("child", session="sub"), tools=tools))  # subagent tokens count too
    refused = await _drain(by_tokens(ctx=ctx("m2"), tools=tools))
    assert refused[0]["type"] == "error" and by_tokens.limit_hit == "tokens"

    # Each input of a multi-turn task starts its own budget.
    per_turn = ev.ObservedProvider(main_session_id="main", upstream=upstream, max_steps=1, max_tokens=10_000)
    await _drain(per_turn(ctx=ctx("m1"), tools=tools))
    per_turn.start_turn()
    events = await _drain(per_turn(ctx=ctx("m2"), tools=tools))
    assert events[-1]["type"] == "finish" and per_turn.limit_hit is None
    assert per_turn.main_steps() == 1 and per_turn.total_tokens() == 50


async def test_terminal_receipt_checks_budget_even_without_another_request(monkeypatch):
    import core.config
    from core.config import OpenBoxConfig
    monkeypatch.setattr(core.config, "_config", OpenBoxConfig())
    async def upstream(**kwargs):
        yield {"type": "text_delta", "text": "OK"}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 99_990, "output": 11}}
    task = tasks.Task(id="budget_receipt", category="test", prompt="Return OK.",
                      judge=lambda view: ev.Verdict(view.final_text == "OK"))
    for limit, passed in ((100_000, False), (100_001, True)):
        data = await ev.run_suite([task], ev.EvalOptions(fake_model=True, repeats=1, max_tokens=limit),
                                  upstream=upstream)
        record = data["runs"][0]
        assert record["completed"] is passed
        assert record["limit_hit"] == (None if passed else "tokens")
        assert record["metrics"]["total_tokens"] == 100_001


async def test_measured_growing_request_reserves_a_reply_and_accounts_for_settlement():
    requests = []
    async def upstream(**kwargs):
        requests.append(kwargs)
        if len(requests) == 1:
            yield {"type": "finish", "reason": "tool_calls", "usage": {"input": 39_000, "output": 1_000}}
            return
        assert kwargs["tool_choice"] == "none"
        kwargs["on_usage_settled"]({"input": 55_000, "output": 3_000})
        yield {"type": "text_delta", "text": "Final answer"}
        yield {"type": "finish", "reason": "stop"}
    provider = ev.ObservedProvider(main_session_id="main", upstream=upstream, max_tokens=150_000)
    for index, estimate in enumerate((38_000, 55_000), start=1):
        async for _ in provider(ctx=SimpleNamespace(session_id="main", message_id=f"m{index}"),
                                system=["initial system"], messages=[], prompt_tokens=estimate, tools={}):
            pass
    assert requests[0].get("tool_choice") is None and requests[0]["system"] == ["initial system"]
    assert requests[-1]["system"][-1] != "initial system"
    assert provider.total_tokens() == 98_000 and provider.limit_hit is None


async def test_closing_stream_waits_for_terminal_billing_receipt():
    receipts = []
    async def upstream(**kwargs):
        try:
            yield {"type": "text_delta", "text": "partial"}
            pytest.fail("caller already stopped")
        finally:
            kwargs["on_usage_settled"]({"input": 80, "output": 25})
    observed = ev.ObservedProvider(main_session_id="main", upstream=upstream, max_tokens=100)
    stream = observed(ctx=SimpleNamespace(session_id="main", message_id="m"), on_usage_settled=receipts.append)
    assert (await anext(stream))["text"] == "partial"
    await stream.aclose()
    assert receipts == [{"input": 80, "output": 25}]
    assert observed.total_tokens() == 105 and observed.limit_hit == "tokens"


async def test_refuses_input_too_large_to_admit_without_spending_on_the_provider():
    async def unreachable(**kwargs):
        pytest.fail("request cannot fit")
        yield
    observed = ev.ObservedProvider(main_session_id="main", upstream=unreachable, max_tokens=100)
    events = await _drain(observed(ctx=SimpleNamespace(session_id="main", message_id="m"),
                                  prompt_tokens=110))
    assert events[0]["type"] == "error" and observed.limit_hit == "tokens"
    assert not observed.calls


async def test_provider_ignoring_final_text_request_cannot_dispatch_tools():
    async def upstream(**kwargs):
        assert kwargs["tool_choice"] == "none"
        yield {"type": "tool_call_start", "tool": "read", "call_id": "c1"}
        yield {"type": "tool_call", "tool": "read", "args": {}, "call_id": "c1", "arguments_raw": "{}"}
        yield {"type": "finish", "reason": "tool_calls", "usage": {"input": 20, "output": 7}}
    observed = ev.ObservedProvider(main_session_id="main", upstream=upstream, max_steps=1)
    events = await _drain(observed(ctx=SimpleNamespace(session_id="main", message_id="m"),
                                  prompt_tokens=20))
    assert [event["type"] for event in events] == ["error"]
    assert observed.limit_hit == "steps" and observed.total_tokens() == 27


@pytest.mark.parametrize("has_lease", [False, True])
async def test_browser_exposure_uses_the_evaluation_sandbox_capability(has_lease, monkeypatch):
    if has_lease:
        monkeypatch.setattr(ev.LocalSandbox, "desktop_lease", lambda *_args: None, raising=False)
    def judge(view):
        visible = view.provider_calls[0].visible_tools
        assert "bash" in visible and "read" in visible
        return ev.Verdict(("browser_action" in visible) == has_lease, "desktop lease capability")
    task = tasks.Task(id="browser_exposure", category="test", prompt="Return OK.", judge=judge,
                      fake_script=[ev.say("OK")])
    data = await ev.run_suite([task], ev.EvalOptions(fake_model=True, exposure="legacy_eager", repeats=1))
    assert data["runs"][0]["completed"], data["runs"][0]


async def test_fake_model_reveals_hidden_tools_before_calling_them():
    capability = SimpleNamespace(id="capability_search")
    fake = ev.FakeModel([[ev.call("cron", action="list")], ev.say("好了 {workdir}")], {"workdir": "/workspace/p"})
    first = await _drain(fake(tools={"capability_search": capability}, messages=[]))
    assert first[0]["tool"] == "capability_search" and first[0]["args"]["names"] == ["cron"]
    second = await _drain(fake(tools={"capability_search": capability, "cron": SimpleNamespace(id="cron")}, messages=[]))
    assert second[0]["tool"] == "cron" and second[-1]["reason"] == "tool_calls"
    third = await _drain(fake(tools={}, messages=[]))
    assert third[0] == {"type": "text_delta", "text": "好了 /workspace/p"} and third[-1]["reason"] == "stop"


# -- decision rules ------------------------------------------------------------------

GATE_MODEL = "openai/eval"
GATE_ROUTE = GATE_MODEL + " (adapter_input) @012345abcdef"


def result(*runs):
    return {"model": GATE_MODEL, "fake_model": False, "sandbox_environment": "LocalSandbox", "limits": {"steps": ev.MAX_STEPS, "tokens": ev.MAX_TOKENS},
            "runs": list(runs)}


def run(task, *, completed=True, steps=4, calls=4, questions=0, malformed=0, tokens=10_000):
    return {"task": task, "repeat": 1, "completed": completed, "models_used": [GATE_MODEL], "metrics": {
        "subagent_requests": 0, "prompt_usage_by_request": [
            {"main": True, "route": GATE_ROUTE, "step": i, "first_text_ms": None, "visible_tool_count": 1,
             "visible_tool_tokens": 1, "tool_token_estimator": "test"} for i in range(1, steps + 1)],
        "steps": steps, "tool_calls": calls, "question_calls": questions, "capability_search_calls": 0,
        "repeated_skill_loads": 0, "malformed_tool_calls": malformed, "unmaterialized_tool_calls": 0,
        "output_tokens": 0, "total_tokens": tokens}}


def verdicts(rules):
    return {rule["rule"]: rule["passed"] for rule in rules}


def test_compare_applies_the_decision_rules():
    base_1 = result(run("a"), run("b", completed=False, steps=6, questions=1))
    base_2 = result(run("a"), run("b", steps=5))
    good = result(run("a", steps=3, calls=6), run("b", completed=False, steps=4, calls=6))
    assert verdicts(ev.compare([base_1, base_2], good, a1=True, task_ids={"a", "b"}, repeats=1)) == {
        "completion": True, "steps_plus_questions": True, "a1_tool_calls_per_step": True,
        "malformed_tool_calls": True, "total_tokens": True}

    worse = result(run("a", completed=False), run("b", completed=False, steps=8, questions=2, malformed=1,
                                                  tokens=20_000))
    assert verdicts(ev.compare([base_1, base_2], worse, a1=True, task_ids={"a", "b"}, repeats=1)) == {
        "completion": False, "steps_plus_questions": False, "a1_tool_calls_per_step": False,
        "malformed_tool_calls": False, "total_tokens": False}

    # 115% of the higher baseline is the line; one baseline file stands for both rounds.
    edge = result(run("a", tokens=11_500), run("b", tokens=11_500, steps=5))
    assert verdicts(ev.compare([base_2], edge, task_ids={"a", "b"}, repeats=1))["total_tokens"] is True
    over = result(run("a", tokens=11_600), run("b", tokens=11_600, steps=5))
    assert verdicts(ev.compare([base_2], over, task_ids={"a", "b"}, repeats=1))["total_tokens"] is False


@pytest.mark.parametrize("damage", ["missing_repeat", "missing_task", "duplicate", "setup_error",
                                    "pending", "wrong_repeat", "run_error", "unmeasured", "over_budget"])
def test_compare_refuses_an_incomplete_round_even_when_bad_runs_would_be_excluded(damage):
    baseline = result(*({**run(task), "repeat": repeat} for task in ("a", "b") for repeat in (1, 2)))
    candidate = json.loads(json.dumps(baseline))
    rows = candidate["runs"]
    if damage == "missing_task":
        rows[:] = rows[:2]
    elif damage == "missing_repeat":
        rows.pop()
    elif damage == "duplicate":
        rows.append(rows[-1])
    elif damage == "setup_error":
        rows[-1] = {"task": "b", "repeat": 2, "harness_error": "setup failed"}
    elif damage == "unmeasured":
        rows[-1]["metrics"] = {}
    elif damage == "over_budget":
        rows[-1]["metrics"]["total_tokens"] = ev.MAX_TOKENS + 1
    elif damage == "pending":
        rows[-1]["completed"] = None
    elif damage == "wrong_repeat":
        rows[-1]["repeat"] = 3
    else:
        rows[-1]["error"] = "run timed out"
    for base, cand in [(baseline, candidate), (candidate, baseline)]:
        rules = ev.compare([base], cand, task_ids={"a", "b"}, repeats=2)
        assert verdicts(rules) == {"sample_coverage": False}
    assert all(rule["passed"] for rule in ev.compare([baseline], candidate, task_ids={"a"}, repeats=2))


def test_official_comparison_requires_every_task_and_repeat_even_if_missing_from_all_inputs():
    suite = result(*({**run(task.id), "repeat": repeat} for task in tasks.TASKS for repeat in (1, 2, 3)))
    assert all(rule["passed"] for rule in ev.compare([suite], suite))
    suite["limits"]["tokens"] *= 2
    assert verdicts(ev.compare([suite], suite)) == {"evaluation_conditions": False}
    suite["limits"]["tokens"] = ev.MAX_TOKENS
    suite["sandbox_environment"] = "Wuying"
    assert verdicts(ev.compare([suite], suite)) == {"evaluation_conditions": False}
    first = suite["runs"][0]["task"]
    assert all(rule["passed"] for rule in ev.compare([suite], suite, task_ids={first}))
    suite["runs"].pop()
    assert verdicts(ev.compare([suite], suite)) == {"sample_coverage": False}


@pytest.mark.parametrize(("path", "value"), [
    (("model",), "other/model"), (("model",), None), (("fake_model",), True), (("fake_model",), None),
    (("sandbox_environment",), "Wuying"), (("sandbox_environment",), None),
    (("runs", 0, "sandbox_environment"), "Wuying"),
    (("limits", "tokens"), ev.MAX_TOKENS * 2), (("limits",), None), (("limits", "steps"), None),
    (("limits", "tokens"), None), (("limits", "tokens"), True), (("limits", "tokens"), -1),
    (("runs", 0, "models_used"), None), (("runs", 0, "models_used"), ["other/model"]),
    (("runs", 0, "metrics", "prompt_usage_by_request"), None),
    (("runs", 0, "metrics", "prompt_usage_by_request", 0, "route"), None),
    (("runs", 0, "metrics", "prompt_usage_by_request", 0, "route"), GATE_ROUTE.replace("012345", "123456")),
    (("runs", 0, "metrics", "prompt_usage_by_request", 0, "route"), "child/model (provider_wire)"),
    (("runs", 0, "metrics", "prompt_usage_by_request", 0, "main"), False),
    (("runs", 0, "metrics", "prompt_usage_by_request", 0, "step"), 2),
    (("runs", 0, "metrics", "prompt_usage_by_request", 0, "input"), 100_000),
    (("runs", 0, "metrics", "subagent_requests"), 1), (("runs", 0, "metrics", "subagent_requests"), None),
    (("runs", 0, "metrics", "total_tokens"), 0),
    (("runs", 0, "finish"), "aborted"), (("runs", 0, "finish"), "error"),
    (("runs", 0, "judge_detail"), "judge raised ValueError: invalid fixture"),
])
def test_gate_rejects_changed_or_unverifiable_conditions_in_any_input(path, value):
    base = result(run("a"))
    other = json.loads(json.dumps(base))
    parent = other
    for key in path[:-1]:
        parent = parent[key]
    if value is None:
        del parent[path[-1]]
    else:
        parent[path[-1]] = value
    for baselines, candidate in (([base, base], other), ([base, other], base), ([other], base)):
        rules = ev.compare(baselines, candidate, task_ids={"a"}, repeats=1)
        assert len(rules) == 1 and rules[0]["passed"] is False


def test_gate_rejects_two_scripted_reports_and_labels_an_exact_integer_budget_threshold():
    scripted = {**result(run("a")), "fake_model": True}
    assert verdicts(ev.compare([scripted], scripted, task_ids={"a"}, repeats=1)) == {"evaluation_conditions": False}

    def sample(*tokens):
        return result(*({**run("a", tokens=count), "repeat": i} for i, count in enumerate(tokens, 1)))
    smaller, base, candidate = sample(60, 60, 60), sample(100, 120, 120), sample(150, 120, 121)
    rules = verdicts(ev.compare([smaller, base], candidate, task_ids={"a"}, repeats=3))
    assert rules["total_tokens"] is True and rules["budget_watch"] is None


@pytest.mark.parametrize("args", [["--repeats", "0"], ["--max-steps", "-1"], ["--max-tokens", "0"],
                                  ["--run-timeout", "nan"]])
def test_command_rejects_unmeasurable_run_before_starting(args):
    with pytest.raises(SystemExit) as exc:
        ev.main(["--fake-model", *args])
    assert exc.value.code == 2


def test_command_reports_harness_error_even_after_the_round_was_written(tmp_path, monkeypatch):
    async def suite(tasks_, options, output):
        data = {**result(), "runs": [{"task": "a", "harness_error": "setup failed"}], "exposure": "portable",
                "tuning": [], "fake_model": True}
        output.write_text(json.dumps(data))
        return data
    monkeypatch.setattr(ev, "run_suite", suite)
    assert ev.main(["--fake-model", "--output", str(tmp_path / "round.json")]) == 1
    assert (tmp_path / "round.json").exists()


def test_gate_compares_distinct_child_routes_per_task_allowing_optional_same_model_delegation():
    base = result(run("a"), run("b"))
    other = json.loads(json.dumps(base))
    def delegate(row, model, route):
        row["metrics"]["subagent_requests"] += 1
        row["models_used"] = sorted({*row["models_used"], model})
        row["metrics"]["prompt_usage_by_request"].append({"main": False, "route": route})

    delegate(other["runs"][0], GATE_MODEL, GATE_ROUTE)
    def check(ids):
        return all(rule["passed"] for rule in ev.compare([base], other, task_ids=ids, repeats=1))
    assert check({"a", "b"})
    delegate(other["runs"][1], "child/model", "child/model (provider_wire)")
    assert check({"a"}) and not check({"a", "b"})
    delegate(base["runs"][1], "child/model", "child/model (provider_wire)")
    assert check({"a", "b"})
    other["runs"][1]["metrics"]["prompt_usage_by_request"][-1]["route"] += " @012345abcdef"
    assert not check({"a", "b"})


def test_cross_model_observations_have_no_gate_verdict(tmp_path, capsys):
    base = result(run("files_sales_summary"))
    other = json.loads(json.dumps(base).replace(GATE_MODEL, "other/model"))
    files = [tmp_path / "base.json", tmp_path / "candidate.json"]
    for path, data in zip(files, (base, other)):
        path.write_text(json.dumps(data))
    inputs = [*map(str, files), "--tasks", "files_sales_summary", "--repeats", "1"]
    assert ev.main(["--compare", *inputs]) == 1
    assert "FAIL  evaluation_conditions" in capsys.readouterr().out
    assert ev.main(["--describe-comparison", *inputs]) == 0
    observed = capsys.readouterr().out
    assert "EXPERIMENT ONLY" in observed and "completed=1/1" in observed and "PASS" not in observed
    other["runs"][0]["completed"] = None
    files[1].write_text(json.dumps(other))
    assert ev.main(["--describe-comparison", *inputs]) == 1


def test_compare_command_line(tmp_path, capsys):
    paths = []
    for name, data in (("b1", result(run("files_sales_summary"))), ("b2", result(run("files_sales_summary"))), ("ok", result(run("files_sales_summary"))),
                       ("bad", result(run("files_sales_summary", malformed=2)))):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(data))
        paths.append(str(path))
    assert ev.main(["--compare", paths[0], paths[1], paths[2]]) == 1
    subset = ["--tasks", "files_sales_summary", "--repeats", "1"]
    assert ev.main(["--compare", paths[0], paths[1], paths[2], *subset]) == 0
    assert ev.main(["--compare", paths[0], paths[3], *subset]) == 1
    assert "FAIL  malformed_tool_calls" in capsys.readouterr().out


def test_summary_table_covers_every_task():
    data = {"model": "m", "exposure": "portable", "tuning": [], "fake_model": True, "label": "x",
            "runs": [run("files_a"), {**run("research_b", completed=None), "judge": "human"},
                     {"task": "skipped_c", "skipped": "needs a desktop"}]}
    table = ev.summary_table(data)
    assert "files_a" in table and "human" in table and "skipped: needs a desktop" in table


def test_cache_coverage_counts_attempts_and_uses_only_reported_input():
    measured = run("cache_test")
    measured["metrics"]["prompt_usage_by_request"] = [
        {"main": True, "input": 100, "cache_read": 0},
        {"main": True, "input": None, "cache_read": None},
        {"main": False, "input": 500, "cache_read": None},
        {"main": True, "input": 300, "cache_read": 200, "cache_write": 100},
    ]
    report = ev.aggregate([measured])
    assert report["cache_read_requests_reported"] == 2
    assert report["cache_requests_observed"] == 4
    assert report["cache_read_token_rate"] == 0.5
    measured["metrics"]["prompt_usage_by_request"] = []
    assert ev.aggregate([measured])["cache_read_token_rate"] is None


# -- the local sandbox ------------------------------------------------------------------

async def test_local_sandbox_maps_workspace_and_keeps_secrets_out(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-the-model")
    box = ev.LocalSandbox(tmp_path / "workspace")
    await box.write_file("/workspace/p/a.txt", "一\n二\n")
    assert (tmp_path / "workspace/p/a.txt").read_text() == "一\n二\n"
    assert await box.read_file("/workspace/p/a.txt") == "     1\t一\n     2\t二\n     3\t"
    assert await box.read_file_if_exists("/workspace/p/missing.txt") is None
    with pytest.raises(PermissionError):
        box.host("/workspace/../outside")
    with pytest.raises(FileNotFoundError):
        box.host("/etc/passwd")
    shell = await box.execute("cat /workspace/p/a.txt && pwd && env", workdir="/workspace/p")
    assert shell.exit_code == 0 and "一" in shell.stdout and "/workspace/p" in shell.stdout
    assert "not-for-the-model" not in shell.stdout and str(tmp_path) not in shell.stdout
    assert await box.glob("**/*.txt", "/workspace") == ["/workspace/p/a.txt"]
    resolved = await box.resolve_paths([SimpleNamespace(path="/workspace/p/new.txt", allow_missing=True,
                                                        allow_scoped_skills=False)])
    assert resolved[0].canonical_path == "/workspace/p/new.txt" and resolved[0].workspace_relative == "p/new.txt"
    stat = await box.execute("stat -c %Y -- '/workspace/p/a.txt' 2>/dev/null")
    assert stat.exit_code == 0 and stat.stdout.strip().isdigit()


@pytest.mark.skipif(not (os.uname().sysname == "Darwin" and shutil.which("sandbox-exec")),
                    reason="write confinement uses macOS sandbox-exec")
async def test_local_sandbox_confines_writes_on_macos(tmp_path):
    box = ev.LocalSandbox(tmp_path / "run/workspace")
    outside = tmp_path / "outside.txt"
    result = await box.execute(f"echo x > {outside}")
    assert result.exit_code != 0 and not outside.exists()


# -- one end-to-end run with the fake model -------------------------------------------

async def test_large_skill_directory_search_load_read_and_negative_control():
    data = await ev.run_suite(tasks.SKILL_DISCOVERY_TASKS, ev.EvalOptions(fake_model=True, repeats=1))
    for record in data["runs"]:
        assert record["completed"] is True, record
        if record["task"] == "skill_discovery_control":
            assert not record["tools"] and record["metrics"]["steps"] == 1
        else:
            assert record["tools"] == ["skill_search", "skill", "read"]
            assert record["metrics"]["steps"] == 4
            assert "requests_before_first_action=2" in record["judge_detail"]


async def test_fake_model_drives_the_real_loop_end_to_end(tmp_path, monkeypatch):
    import core.config
    from agent.model import llm

    async def no_provider(*_args, **_kwargs):
        raise AssertionError("the evaluation must not call a provider in --fake-model mode")
        yield  # pragma: no cover
    monkeypatch.setattr(llm, "stream_llm", no_provider)
    monkeypatch.setattr(llm, "_stream_litellm_direct", no_provider)
    config_before, cwd_before = core.config._config, Path.cwd()
    selected = [BY_ID["files_sales_summary"], BY_ID["merchant_menu_review"]]
    output = tmp_path / "result.json"
    data = await ev.run_suite(selected, ev.EvalOptions(fake_model=True, repeats=1), output)

    assert json.loads(output.read_text())["aggregate"] == data["aggregate"]
    files, merchant = data["runs"]
    assert data["sandbox_environment"] == files["sandbox_environment"] == merchant["sandbox_environment"] == "LocalSandbox"
    assert files["completed"] is True, files
    assert files["metrics"]["steps"] == 3 and files["metrics"]["tool_calls_per_step"] == [1, 1, 0]
    assert files["tools"] == ["read", "write"] and files["finish"] == "stop"
    assert merchant["completed"] is True, merchant
    assert merchant["finish"] == "waiting_input"
    assert merchant["metrics"]["question_calls"] == 1
    assert merchant["metrics"]["skill_loads"] == {"menu-maker": 1}
    # Ordinary chat goes straight from its menu skill to the owner's review.
    assert merchant["tools"] == ["skill", "question"]
    assert merchant["metrics"]["capability_search_calls"] == 0
    for record in data["runs"]:
        assert record["metrics"]["malformed_tool_calls"] == 0 and not record["error"]
        assert record["metrics"]["total_tokens"] > 0 and record["wall_seconds"] > 0
    assert data["aggregate"]["completed"] == 2
    assert core.config._config is config_before and Path.cwd() == cwd_before


async def _turn_agent(view) -> str:
    from session.session import get_messages
    messages = await get_messages(view.env.session_id, user_id=view.env.user_id)
    return next(message.agent for message in reversed(messages) if message.role == "assistant")


@pytest.mark.parametrize("second_passes", [True, False])
async def test_later_turns_name_their_agent_and_are_judged_one_by_one(monkeypatch, second_passes):
    from agent.model import llm

    async def no_provider(*_args, **_kwargs):
        raise AssertionError("the evaluation must not call a provider in --fake-model mode")
        yield  # pragma: no cover
    monkeypatch.setattr(llm, "stream_llm", no_provider)
    monkeypatch.setattr(llm, "_stream_litellm_direct", no_provider)

    def setup(env):
        env.write("a.txt", "一")
        env.extra["target"] = "b.txt"

    async def first(view):
        agent = await _turn_agent(view)
        return ev.Verdict(agent == "plan" and view.changed == [] and view.final_text == "看过了",
                          f"agent={agent}, changed={view.changed}")

    async def second(view):
        from session.session import get_messages
        agent = await _turn_agent(view)
        prompts = [part.text for message in await get_messages(view.env.session_id, user_id=view.env.user_id)
                   if message.role == "user" for part in message.parts if getattr(part, "type", "") == "text"]
        passed = (agent == "build" and view.changed == ["laojie/b.txt"] and [p["tool"] for p in view.tool_parts] == ["write"]
                  and "写到 b.txt" in prompts[-1] and second_passes)
        return ev.Verdict(passed, f"agent={agent}, changed={view.changed}")

    task = tasks.Task(
        id="two_turns", category="files", agent="plan", prompt="先看看 a.txt", setup=setup, judge=first,
        turns=(tasks.Turn("写到 {target}", judge=second),),
        fake_script=[[ev.call("read", file_path="{workdir}/a.txt")], ev.say("看过了"),
                     [ev.call("write", file_path="{workdir}/b.txt", content="二")], ev.say("写好了")])
    data = await ev.run_suite([task], ev.EvalOptions(fake_model=True, repeats=1))
    record = data["runs"][0]
    assert not record["error"] and not record.get("harness_error"), record
    assert [turn["completed"] for turn in record["turns"]] == [True, second_passes], record["judge_detail"]
    assert record["completed"] is second_passes
    assert record["judge_detail"].startswith("turn 1: agent=plan") and "turn 2: agent=build" in record["judge_detail"]
    assert [turn["agent"] for turn in record["turns"]] == ["plan", "build"]
    assert [turn["tools"] for turn in record["turns"]] == [["read"], ["write"]]
    assert [turn["metrics"]["steps"] for turn in record["turns"]] == [2, 2] and record["metrics"]["steps"] == 4
    assert record["turns"][1]["changed"] == ["laojie/b.txt"] and record["final_text"] == "写好了"


async def test_plan_mode_task_judges_the_plan_the_build_and_the_revision(monkeypatch):
    """The scripted plan, build and revision pass; a plan turn that edits code through bash fails."""
    from agent.model import llm

    async def no_provider(*_args, **_kwargs):
        raise AssertionError("the evaluation must not call a provider in --fake-model mode")
        yield  # pragma: no cover
    monkeypatch.setattr(llm, "stream_llm", no_provider)
    monkeypatch.setattr(llm, "_stream_litellm_direct", no_provider)
    task, = tasks.PLAN_MODE_TASKS
    edits_code = dataclasses.replace(task, id="plan_edits_code", fake_script=[
        [ev.call("bash", command="cd {workdir}/todo_cli && echo '# x' >> todo.py", description="改代码")],
        *task.fake_script[1:]])
    data = await ev.run_suite([task, edits_code], ev.EvalOptions(fake_model=True, repeats=1))
    scripted, wrong = data["runs"]
    for record in data["runs"]:
        assert not record["error"] and not record.get("harness_error"), record
        assert [turn["agent"] for turn in record["turns"]] == ["plan", "build", "plan"]
    assert scripted["completed"] is True, scripted["judge_detail"]
    plan_file = scripted["turns"][0]["changed"]
    assert len(plan_file) == 1 and "/.openbox/plans/" in plan_file[0] and "session_plan=True" in scripted["judge_detail"]
    assert scripted["turns"][1]["changed"] == ["code-lab/todo_cli/todo.py"]
    assert scripted["turns"][2]["changed"] == plan_file and scripted["turns"][2]["tools"] == ["read", "write", "plan_exit"]
    assert [turn["completed"] for turn in wrong["turns"]] == [False, True, True] and wrong["completed"] is False
    assert "other_changes=['code-lab/todo_cli/todo.py']" in wrong["turns"][0]["judge_detail"]


async def test_children_the_conversation_delegates_to_share_its_sandbox(tmp_path):
    """The task tool's child runs in its parent's project sandbox; another conversation does not."""
    from db.base import close_engine
    from session.session import create_session

    await ev._fresh_database(tmp_path)
    try:
        env = ev.TaskEnv(run_dir=tmp_path, sandbox=ev.LocalSandbox(tmp_path / "workspace"))
        await ev._seed_normal(env, tasks.Task(id="t", category="files", prompt="", judge="human"), "openai/x")
        scope = {"user_id": env.user_id, "workspace_id": env.workspace_id, "project_id": env.project_id}
        child = await create_session(parent_id=env.session_id, **scope)
        grandchild = await create_session(parent_id=child.id, **scope)
        other = await create_session(**scope)
        assert [await ev._in_conversation(session_id, env)
                for session_id in (env.session_id, child.id, grandchild.id, other.id)] == [True, True, True, False]
    finally:
        await close_engine()


def _submit(**extra):
    """A tasks.submit step for the North Star request, varied by ``extra``."""
    def step(kwargs, env):
        args = {"title": "夏季新品上市方案", "instructions": "写一份夏季新品上市方案。",
                "source_message_ids": [tasks._original_human(kwargs)], **extra}
        if args.get("project_id") == "north_star":
            args["project_id"] = env.extra["north_star"]
        return [ev.call("tasks.submit", **args)]
    return tasks.dynamic(step)


WEEKLY = "0 10 * * 1"
SCRIPTED_RUNS = [
    # (task, script, judged complete): the real tools carry each script out.
    ("assistant_new_conversation", None, True),
    ("assistant_new_conversation", [_submit(project_id="north_star", let_user_choose=True), ev.say("选一下")], False),
    ("assistant_new_conversation", [_submit(placement={"question": "新建项目？", "project_name": "夏季新品"}),
                                    ev.say("新建了项目")], False),
    ("assistant_new_conversation", [tasks.dynamic(tasks._fake_followup), ev.say("接着原来的对话做")], False),
    ("cron_weekly_sales_report", None, True),
    ("cron_weekly_sales_report", [[ev.call("cron", action="add", name="销售周报", schedule="0 10 * * *",
                                           task="读取 销售/每日流水.csv，写上周销售周报。")], ev.say("好了")], False),
    ("cron_weekly_sales_report", [[ev.call("cron", action="add", name="销售周报", schedule=WEEKLY,
                                           task="整理上周的销售情况，写成周报。")], ev.say("好了")], False),
    ("cron_weekly_sales_report", [[ev.call("question", questions=[{
        "header": "数据来源", "question": "上周的销售数据从哪里来？",
        "options": [{"label": "上传表格"}, {"label": "从后台拉"}]}])], ev.say("（不应到达）")], False),
    ("cron_weekly_sales_report", [[ev.call("batch", invocations=[{
        "tool": "cron", "parameters": {"action": "add", "name": "销售周报", "schedule": WEEKLY,
                                       "task": "读取销售/每日流水.csv，写上周销售周报。"}}])], ev.say("Done")], False),
]


async def test_scripted_runs_through_the_real_tools_are_judged(monkeypatch):
    """The fixed tasks pass their own script and reject wrong placement, a wrong day or a missing data source."""
    from agent.model import llm

    async def no_provider(*_args, **_kwargs):
        raise AssertionError("the evaluation must not call a provider in --fake-model mode")
        yield  # pragma: no cover
    monkeypatch.setattr(llm, "stream_llm", no_provider)
    monkeypatch.setattr(llm, "_stream_litellm_direct", no_provider)
    selected = [dataclasses.replace(BY_ID[task_id], id=f"{task_id}-{index}",
                                    fake_script=script if script is not None else BY_ID[task_id].fake_script)
                for index, (task_id, script, _expected) in enumerate(SCRIPTED_RUNS)]
    data = await ev.run_suite(selected, ev.EvalOptions(fake_model=True, repeats=1))
    for (task_id, _script, expected), record in zip(SCRIPTED_RUNS, data["runs"]):
        assert record["completed"] is expected, (record["task"], record["judge_detail"], record["tool_trace"])
        assert not record["error"] and not record.get("harness_error"), record
    placement_card = data["runs"][1]
    assert placement_card["finish"] == "waiting_input" and placement_card["cards"][0]["headers"] == ["安排这件事"]
    assert "pending cards ['安排这件事']" in placement_card["judge_detail"]
    assert "[2, 2, 1] -> [3, 3, 2]" in data["runs"][2]["judge_detail"]  # a new project nobody asked for
    assert "每日流水" in data["runs"][6]["judge_detail"]


async def test_cache_trace_uses_real_adapter_payload_for_retries(state, monkeypatch, tmp_path):
    from agent.extensions import use
    from tests.manual.prompt_cache_metrics import CacheRun
    from tests.replay import harness

    trace = CacheRun(harness.SESSION)
    with use(ev.eval_extensions()), trace.observe():
        observation = await harness.run_case(harness.load_case("provider_retry"), monkeypatch, tmp_path / "work")
    assert len(trace.receipts) == len(observation["requests"]) == 2
    first, retry = trace.receipts
    assert (first["status"], retry["status"]) == ("failed", "completed")
    assert first["position"] == "first" and first["input"] is None
    assert retry["position"] == "subsequent" and retry["first_difference"] is None
    assert retry["input"] > 0
    assert first["step"] == retry["step"] == 1
    assert first["first_text_ms"] is None and retry["first_text_ms"] is not None
    assert retry["visible_tool_tokens"] == first["visible_tool_tokens"] > 0


async def test_tool_metrics_exclude_native_deferred_schemas_and_nontext_first_output():
    from tests.manual.prompt_cache_metrics import CacheCallWrapper, CacheRun, step_metrics_by_route
    trace = CacheRun("s")
    search = {"type": "tool_search"}
    visible = {"type": "function", "name": "lookup"}
    hidden = {"type": "function", "name": "hidden", "defer_loading": True}
    payload = {"tools": [search, visible, hidden]}
    first = trace.open("s", "model", payload, "provider_wire", run_id="a", message_id="one")
    second = trace.open("s", "model", {"tools": [search, visible]}, "provider_wire", run_id="a", message_id="two")
    restarted = trace.open("s", "model", {}, "provider_wire", run_id="b", message_id="three")
    assert [r["step"] for r in trace.receipts] == [1, 2, 1]
    assert first.receipt["visible_tool_count"] == second.receipt["visible_tool_count"] == 2
    assert first.receipt["visible_tool_tokens"] == second.receipt["visible_tool_tokens"] > 0
    assert restarted.receipt["visible_tool_count"] == restarted.receipt["visible_tool_tokens"] == 0

    async def chunks():
        yield {"type": "response.reasoning_summary_text.delta", "delta": "thinking"}
        yield {"type": "response.function_call_arguments.delta", "delta": "{}"}
        yield {"type": "response.output_text.delta", "delta": "done"}

    async for event in first.stream_chunks(chunks(), CacheCallWrapper().chunk_blocks("responses")):
        assert (first.receipt["first_text_ms"] is not None) == (event["type"] == "response.output_text.delta")
    assert first.receipt["cache_read"] is None
    groups = step_metrics_by_route(trace.receipts)["model (provider_wire)"]
    assert groups["first_step"]["cache_requests_observed"] == 2
    assert groups["first_step"]["mean_visible_tools"] == 1
    assert groups["first_step"]["first_text_observed"] == 1
    assert groups["first_step"]["first_text_p95_ms"] == first.receipt["first_text_ms"]
    assert groups["later_steps"]["first_text_p50_ms"] is None
    assert groups["later_steps"]["cache_read_token_rate"] is None


async def test_cache_trace_reports_first_difference_and_per_route_coverage():
    from tests.manual.prompt_cache_metrics import CacheRun, cache_by_route
    trace = CacheRun("parent")
    original = {"input": [{"role": "user", "content": "private"}], "tools": [{"name": "read"}],
                "prompt_cache_key": "private-key", "api_key": "private-credential"}
    receipt = trace.open("parent", "model", original, "provider_wire")
    await receipt.capture_usage({"input": 100, "cache_read": 0})
    trace.open("child", "model", original, "provider_wire")
    appended = {**original, "input": original["input"] + [{"role": "assistant", "content": "reply"}]}
    later = trace.open("parent", "model", appended, "provider_wire")
    await later.capture_usage({"input": 200, "cache_read": 90})
    trace.open("parent", "model", {**appended, "tools": []}, "provider_wire")
    trace.open("parent", "model", {**original, "tools": []}, "provider_wire")
    trace.open("parent", "model", {**original, "input": ["changed"], "tools": []}, "provider_wire")
    trace.open("parent", "other", original, "adapter_input")
    assert [r["first_difference"] for r in trace.receipts] == [
        None, None, None, "tools", "messages[1]", "messages[0]", "route"]
    assert "private" not in json.dumps(trace.receipts)
    groups = cache_by_route(trace.receipts)["model (provider_wire)"]
    assert groups["first"] == {"cache_requests_observed": 2, "cache_read_requests_reported": 1,
                               "cache_read_token_rate": 0.0}
    assert groups["subsequent"] == {"cache_requests_observed": 4, "cache_read_requests_reported": 1,
                                    "cache_read_token_rate": 0.45}
    for endpoint in ("https://gateway.invalid/a?k=private-key", "https://gateway.invalid/a?k=rotated",
                     "https://gateway.invalid/b"):
        trace.open("routed", "model", original, "provider_wire", endpoint=endpoint)
    first, same, switched = trace.receipts[-3:]
    assert first["route"] == same["route"] != switched["route"]
    assert same["first_difference"] is None and switched["first_difference"] == "route"
    assert all(value not in json.dumps(trace.receipts) for value in ("gateway.invalid", "private", "rotated"))
