"""The question-continuation registry: products register kinds, interpreters and cards; the kernel imports none."""
from types import SimpleNamespace

import pytest

import main
from agent import extensions as ext
from question import cards
from question.continuation import UnknownContinuation, _apply


def _row(kind, status="answered", answers=(("A",),), **continuation):
    return SimpleNamespace(id="q1", user_id="u", session_id="s", part_id=None, status=status,
                           questions=[{"question": "Pick one"}], answers=[list(a) for a in answers],
                           continuation={"kind": kind, **continuation})


def test_the_entry_point_registers_what_the_kernel_used_to_import():
    registry = main._build_kernel_extensions(None)
    # cron_create is the scheduled-task confirmation (cron/confirmation.py), required by kernel_plugins.
    assert set(registry.question_continuations) == {"plan_exit", "memory_proposal", "memory_forget", "cron_create"}
    # The order question/continuation.py tried them in before the registry.
    assert [(item.name, item.order) for item in registry.answer_interpreters] == [
        ("assistant.task_setup", 100), ("assistant.placement", 200), ("assistant.confirmation", 300),
        ("desktop_takeover", 400)]
    # media_template_save is the Light template save card (light/tools/media_template.py), required by kernel_plugins.
    assert set(registry.card_kinds) == {"video_model_switch", "light_example_pick", "media_template_save"}


def test_each_product_registers_the_tools_whose_own_call_files_its_cards():
    from question.question import QUESTION_TOOL_CONTINUATIONS, _tool_continuation

    assert QUESTION_TOOL_CONTINUATIONS == {"question": "question", "plan_enter": "plan_enter"}
    registry = main._build_kernel_extensions(None)
    owners = {item.name: item.plugin for item in registry.registrations if item.slot == "question_tools"}
    assert owners == {
        "desktop_takeover": "tool.products", "video_generate": "video",
        **dict.fromkeys(("tasks.followup", "tasks.submit", "assets.attach", "requests.answer", "requests.revise",
                         "projects.delete", "sessions.delete", "tasks.delete"), "assistant"),
        **dict.fromkeys(("example_pick", "media_template", "image_gen", "footage_analyze"), "light.prompt"),
    }
    with ext.use(registry):
        assert {_tool_continuation(tool) for tool in owners} == {"question"}
        assert _tool_continuation("batch") is None
    with ext.use(ext.KernelExtensions()):
        assert _tool_continuation("tasks.followup") is None and _tool_continuation("question") == "question"


def test_a_question_tool_resumes_one_kind():
    registry = ext.KernelExtensions()
    registry.add_question_tools({"card_tool"})
    with pytest.raises(ValueError, match="already registered"):
        registry.add_question_tools({"card_tool"})
    with pytest.raises(ValueError, match="registered question tool"):
        registry.add_question_continuation(SimpleNamespace(kind="custom", apply_locked=_apply_nothing,
                                                           tools=frozenset({"card_tool"})))
    registry.add_question_continuation(SimpleNamespace(kind="custom", apply_locked=_apply_nothing,
                                                       tools=frozenset({"custom_tool"})))
    with pytest.raises(ValueError, match="already registered"):
        registry.add_question_tools({"custom_tool"})
    with pytest.raises(TypeError, match="tool ids"):
        registry.add_question_tools({""})


def test_the_forget_card_stays_with_the_cleanup_unit():
    from memory.plugin import MemoryCleanup
    registry = ext.KernelExtensions().add(MemoryCleanup())
    assert set(registry.question_continuations) == {"memory_forget"}


async def _apply_nothing(db, session, row, answer):
    return {}, []


def test_kernel_kinds_and_duplicates_cannot_be_registered():
    registry = ext.KernelExtensions()
    for kind in sorted(ext.KERNEL_CONTINUATIONS):
        with pytest.raises(ValueError):
            registry.add_question_continuation(SimpleNamespace(kind=kind, apply_locked=_apply_nothing))
    registry.add_question_continuation(SimpleNamespace(kind="custom", apply_locked=_apply_nothing))
    with pytest.raises(ValueError):
        registry.add_question_continuation(SimpleNamespace(kind="custom", apply_locked=_apply_nothing))
    card = SimpleNamespace(kind="card", voice_label="card", apply=_apply_nothing)
    registry.add_card_kind(card)
    with pytest.raises(ValueError):
        registry.add_card_kind(card)


@pytest.mark.parametrize("status", ["answered", "rejected"])
async def test_a_registered_kind_owns_its_answer_and_its_dismissal(status):
    seen = []

    class Handler:
        kind = "custom"

        async def apply_locked(self, db, session, row, answer):
            seen.append((db, session, row.status, answer.questions, answer.answers, dict(answer.metadata),
                         answer.reply_ref))
            return {"title": "handled", "output": "ok", "metadata": answer.metadata}, [{"type": "e"}]

    registry = ext.KernelExtensions()
    registry.add_question_continuation(Handler())
    with ext.use(registry):
        result, events = await _apply("db", "session", _row("custom", status))
    assert result["title"] == "handled" and events == [{"type": "e"}]
    assert seen == [("db", "session", status, ["Pick one"], [["A"]],
                     {"questions": ["Pick one"], "answers": [["A"]], "question_id": "q1", "question_status": status},
                     {})]


async def test_an_unregistered_kind_is_skipped_when_dismissed_and_refused_when_answered():
    with ext.use(ext.KernelExtensions()):
        skipped, _ = await _apply(None, None, _row("memory_forget", "rejected", memory_id="m"))
        assert skipped["title"] == "Question skipped" and skipped["metadata"]["rejected"] is True
        with pytest.raises(UnknownContinuation) as unknown:
            await _apply(None, None, _row("memory_proposal", memory_id="m", workspace_id="w"))
        assert unknown.value.kind == "memory_proposal"


async def test_interpreters_run_by_order_and_the_first_result_wins():
    calls = []

    class Interpreter:
        def __init__(self, name, order, result):
            self.name, self.order, self.result = name, order, result

        async def interpret_locked(self, db, session, row, answer):
            calls.append(self.name)
            answer.metadata[self.name] = True
            return None if self.result is None else {"title": self.result, "output": "",
                                                     "metadata": answer.metadata}

    registry = ext.KernelExtensions()
    for item in (Interpreter("late", 300, "late result"), Interpreter("first", 100, None),
                 Interpreter("second", 200, "second result"), Interpreter("tie", 200, "never")):
        registry.add_answer_interpreter(item)
    with ext.use(registry):
        result, events = await _apply(None, None, _row("question"))
    assert calls == ["first", "second"] and events == []
    assert result["title"] == "second result" and result["metadata"]["first"] is True


async def test_with_no_interpreter_the_kernel_reports_the_plain_answer():
    with ext.use(ext.KernelExtensions()):
        result, _ = await _apply(None, None, _row("question"))
        assisted, _ = await _apply(None, None, _row("question", answered_by={"kind": "assistant"}))
    assert (result["title"], result["output"]) == ("Answered 1 questions", "User answers: Pick one: A")
    assert assisted["title"] == "由个人助理代答" and assisted["metadata"]["answered_by"] == "assistant"


def test_card_kinds_come_from_the_installed_registry():
    from video.tools import model_card as video_model_card
    assert cards.get(video_model_card.KIND) is video_model_card.CARD
    with ext.use(ext.KernelExtensions()):
        assert cards.get(video_model_card.KIND) is None and cards.kinds() == {}
        registered = cards.register(cards.CardKind(kind="probe_card", voice_label="probe", apply=None))
        try:
            assert cards.get("probe_card") is registered
        finally:
            cards._KINDS.pop("probe_card")
    with pytest.raises(ValueError):
        cards.register(cards.CardKind(kind=video_model_card.KIND, voice_label="x", apply=None))
