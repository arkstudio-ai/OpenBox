"""Plan mode as one plugin (tool.builtin.plan_mode): the switch text and the plan card."""
from types import SimpleNamespace

import pytest

from agent.extensions import ContextStep, ContextTurn
from tests.replay import harness
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tool.builtin.plan_mode import BUILD_SWITCH_PROMPT, PLAN_MODE_OPENING, PlanModeRun


@pytest.fixture(autouse=True)
def sqlite_only(monkeypatch):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)


def _user_message_with(messages, text):
    return next(m for m in messages if m["role"] == "user" and text in str(m["content"]))


async def test_every_plan_turn_carries_the_reminder_on_its_input_and_history_keeps_none(state, monkeypatch, tmp_path):
    case = harness.load_case("multi_turn")
    for turn in case["turns"][1:]:
        turn["agent"] = "plan"
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    requests = {}
    for request in observed["requests"]:
        requests.setdefault(request["turn"], []).append(request["body"]["messages"])
    (build,), (plan_tool, plan_reply), (later,) = requests[1], requests[2], requests[3]
    second_input, third_input = case["turns"][1]["user"], case["turns"][2]["user"]

    assert PLAN_MODE_OPENING not in str(build)
    # On the turn's input, once, the same in every step: never in the system message.
    for messages in (plan_tool, plan_reply):
        assert str(messages).count("## Plan Workflow") == 1
        assert PLAN_MODE_OPENING in str(_user_message_with(messages, second_input)["content"])
        assert PLAN_MODE_OPENING not in messages[0]["content"]
    assert plan_reply[:len(plan_tool)] == plan_tool
    # The next plan turn carries it on its own input; the earlier input is back to the person's words.
    assert str(later).count("## Plan Workflow") == 1
    assert PLAN_MODE_OPENING in str(_user_message_with(later, third_input)["content"])
    assert PLAN_MODE_OPENING not in str(_user_message_with(later, second_input)["content"])
    assert later[0] == plan_tool[0]

    # The plan step's reply became the plan card; the later step refreshed nothing.
    cards = [part for message in observed["messages"] for part in message.get("parts", [])
             if part.get("type") == "plan"]
    assert [(card["status"], card["content"]) for card in cards] == [
        ("writing", case["turns"][1]["replies"][-1]["text"])]


def _message(message_id, role, agent):
    return SimpleNamespace(id=message_id, role=role, agent=agent, parts=[])


def _step(history, *, agent, session, sandbox, step=1):
    turn = ContextTurn(session=session, session_id=session.id, user_id="u1", run_id="run", model_id="m",
                       user_message=next(m for m in reversed(history) if m.role == "user"),
                       history=history, config=None)
    return ContextStep(turn=turn, ctx=SimpleNamespace(agent_id=agent, sandbox=sandbox, run_fence=None), step=step)


# A /v1 session (api_key_id) is memory-isolated but not an assistant Task's execution.
@pytest.mark.parametrize("policy, api_key_id, switched", [
    ("standard", None, True), ("standard", "key-1", True), ("assistant_isolated", None, False)])
async def test_the_first_build_turn_after_plan_mode_carries_the_switch_for_all_its_steps(
        monkeypatch, policy, api_key_id, switched):
    path = "/workspace/.openbox/plans/weekend.md"
    async def plan_path(_):
        return path
    commands = []
    async def execute(command, **_):
        commands.append(command)
        return SimpleNamespace(stdout="exists", exit_code=0)
    monkeypatch.setattr("session.session.plan_path_for", plan_path)
    session = SimpleNamespace(id="s1", kind="normal", memory_policy=policy, api_key_id=api_key_id)
    sandbox = SimpleNamespace(execute=execute)
    history = [_message("u1", "user", "plan"), _message("a1", "assistant", "plan"), _message("u2", "user", "build")]
    run = PlanModeRun()

    first = await run.contribute(_step(history, agent="build", session=session, sandbox=sandbox))
    # Step 2 of the same turn: the newest assistant message is this turn's own build step.
    later = await run.contribute(_step([*history, _message("a2", "assistant", "build")],
                                       agent="build", session=session, sandbox=sandbox, step=2))
    if not switched:
        assert first is later is None and not commands
        return
    assert first.fragment.startswith(BUILD_SWITCH_PROMPT) and path in first.fragment
    assert later.fragment == first.fragment
    # Only probed, once for the turn: leaving plan mode never makes a directory.
    assert len(commands) == 1 and commands[0].startswith("test -f")



async def test_a_v1_plan_is_reviewed_on_its_card(state, monkeypatch, tmp_path):
    """A /v1 session is memory-isolated, but no parent question reviews its plan: its card does."""
    import db.base as database
    from sqlalchemy import update
    from db.models.session import Session
    async with database.get_db_session() as db:
        await db.execute(update(Session).where(Session.id == harness.SESSION).values(api_key_id="key-1"))
    case = harness.load_case("multi_turn")
    case["turns"][1]["agent"] = "plan"
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    cards = [part for message in observed["messages"] for part in message.get("parts", [])
             if part.get("type") == "plan"]
    assert [(card["status"], card["review_via_question"]) for card in cards] == [("writing", False)]
