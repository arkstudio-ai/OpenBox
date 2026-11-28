"""Session kinds: the policy the kernel asks instead of branching on ``Session.kind``.

docs/kernel-refactor/assistant-session-kind.md. The kernel's default is a
plain build session; the assistant plugin registers the ``assistant`` kind.
"""
from types import SimpleNamespace

import pytest

from agent import extensions as ext


class _Kind(ext.PlainSessionKind):
    kind = "private_desk"
    bound_agent = "desk"
    owner_only = True
    reserved_tools = frozenset({"desk.only"})


def test_an_unregistered_kind_is_a_plain_build_session():
    with ext.use(ext.KernelExtensions()):
        for subject in ("normal", "cron", "assistant", None, SimpleNamespace(kind="assistant"), SimpleNamespace()):
            assert ext.session_kind(subject) is ext.PLAIN_SESSION_KIND
        plain = ext.PLAIN_SESSION_KIND
        assert plain.bound_agent is None and plain.defaults is None and not plain.owner_only
        assert plain.deletable and plain.forkable and plain.uses_sandbox and plain.auto_title
        assert not (plain.turn_budget or plain.rolling_summary or plain.protects_current_input or plain.fixed_project)
        assert plain.interruption_note_opens_turn and plain.reserved_tools == frozenset()
        assert plain.summary_instructions is None
        assert ext.agent_session_kind("assistant") is None and ext.reserved_agents() == frozenset()
        assert ext.owner_only_kinds() == () and ext.reserved_tools("normal") == frozenset()
        assert ext.tool_restrictions() == ()
        part = {"type": "tool", "tool": "anything"}
        assert ext.guard_history_part(part, projected_kind="assistant") is part


async def test_plain_hooks_change_nothing():
    plain = ext.PLAIN_SESSION_KIND
    messages = [object()]
    assert await plain.step_view(ext.KindStep(None, "s", "u", "r", 1)) is None
    assert await plain.project_history(None, messages, ctx=None, for_compaction=False) is messages
    assert await plain.select_turn_locked(None, None, include_next_turn=True) is None
    assert await plain.system_prompt(ext.PromptRequest(agent_name="build", model_id="m")) is None
    assert plain.interruption_marker(reason="stop", run_id="r", generation=1) == {}
    assert plain.model_request_context({"mode": "ordinary"}) is None
    assert not await plain.ends_turn(None, None) and plain.agent_definition() is None


def test_a_registered_kind_answers_for_its_sessions_only():
    registry = ext.KernelExtensions()
    registry.add_session_kind(_Kind())
    with ext.use(registry):
        assert isinstance(ext.session_kind(SimpleNamespace(kind="private_desk")), _Kind)
        assert ext.session_kind("normal") is ext.PLAIN_SESSION_KIND
        assert ext.agent_session_kind("desk").kind == "private_desk"
        assert ext.reserved_agents() == frozenset({"desk"}) and ext.owner_only_kinds() == ("private_desk",)
        # Reserved tools are withheld from every other kind, never from their own.
        assert ext.reserved_tools("normal") == frozenset({"desk.only"})
        assert ext.reserved_tools("private_desk") == frozenset()


def test_a_kind_and_a_bound_agent_register_once():
    registry = ext.KernelExtensions()
    registry.add_session_kind(_Kind())
    with pytest.raises(ValueError, match="already registered"):
        registry.add_session_kind(_Kind())

    class Other(_Kind):
        kind = "other_desk"

    with pytest.raises(ValueError, match="already bound"):
        registry.add_session_kind(Other())
    registry.seal()
    with pytest.raises(RuntimeError):
        registry.add_session_kind(type("Late", (_Kind,), {"kind": "late", "bound_agent": None})())


async def test_a_required_prompt_section_fails_the_prompt_and_an_optional_one_is_skipped():
    class Broken:
        name, order = "broken", 1

        async def render(self, request):
            raise RuntimeError("down")

    class Required(Broken):
        name, required = "required", True

    request = ext.PromptRequest(agent_name="build", model_id="m")
    optional = ext.KernelExtensions()
    optional.add_prompt_section(Broken())
    with ext.use(optional):
        assert await ext.render_prompt_sections(request) == []
    required = ext.KernelExtensions()
    required.add_prompt_section(Required())
    with ext.use(required), pytest.raises(RuntimeError, match="down"):
        await ext.render_prompt_sections(request)
