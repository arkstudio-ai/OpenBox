"""The production plugin list is one list, checked at startup, and the kernel never runs without one.

Before this, the registry defaulted to empty and every lookup quietly answered
"nothing registered": a process that forgot to install it ran model calls
unmetered, turns without Task holds and assistant sessions as plain ones.
"""
import pytest

import kernel_plugins
from agent import extensions as ext
from agent.extensions import KernelExtensions, KernelExtensionsNotInstalled


def _plugin_names(registry):
    return [plugin.name for plugin in registry.plugins]


def test_the_production_list_has_every_required_role():
    registry = kernel_plugins.production_extensions()
    assert kernel_plugins.missing(registry) == []
    assert kernel_plugins.verify(registry) is registry


def test_main_and_the_tests_install_that_same_list(kernel_extensions):
    import main

    production = main._build_kernel_extensions(None)
    assert _plugin_names(production) == _plugin_names(kernel_plugins.production_extensions())
    assert _plugin_names(kernel_extensions) == _plugin_names(production)


async def test_behavior_eval_installs_the_production_tool_and_permission_surface(monkeypatch):
    from agent.agent import get_agent
    from agent.extensions import use
    from agent.model.tool_payload import _parameters_schema
    from agent.tools.resolution import resolve_step_tools
    from permission.permission import Rule
    from tests.manual.agent_behavior_eval import eval_extensions
    from tool.framework import registry as tools

    async def signature(registry):
        with use(registry):
            monkeypatch.setattr(tools, "_tools", {})
            tools.register_builtin_tools(load_custom=False)
            registered = [(tool.id, tool.description, _parameters_schema(tool), tool.source,
                           tool.plane, tool.sandbox_required, tool.parallel_safe, tool.batch_serial_safe)
                          for tool in tools.list_tools()]
            profiles = {}
            for agent in ("build", "plan", "assistant"):
                for denied in (None, "read"):
                    rules = [Rule(permission=denied, pattern="*", action="deny")] if denied else []
                    step = await resolve_step_tools(get_agent(agent), None, rules)
                    profiles[agent, denied] = list(step)
            assert "read" in profiles["build", None] and "read" not in profiles["build", "read"]
            return registered, profiles

    production = kernel_plugins.production_extensions()
    evaluation = eval_extensions()
    assert _plugin_names(evaluation) == _plugin_names(production)
    assert await signature(evaluation) == await signature(production)
    for slot in ("tool_guards", "tool_restrictions", "tool_wrappers", "approval_interactions"):
        assert [item.name for item in getattr(evaluation, slot)] == [item.name for item in getattr(production, slot)]
    assert [item.name for item in evaluation.tool_admissions] == [
        *(item.name for item in production.tool_admissions), "eval.external_actions"]


@pytest.mark.parametrize("limit", ["3", "10"])
def test_repeated_production_registration_reuses_batch_and_image_definitions(monkeypatch, limit):
    from tool.framework import registry

    monkeypatch.setattr(registry, "_tools", {})
    monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", limit)
    registry.register_builtin_tools(load_custom=False)
    image, batch = registry.get_tool("image_gen"), registry.get_tool("batch")
    registry.register_builtin_tools(load_custom=False)
    assert registry.get_tool("image_gen") is image
    assert registry.get_tool("batch") is batch
    assert f"up to {limit} calls per response" in batch.description


def test_assistant_private_tools_have_a_declared_session_policy(kernel_extensions):
    catalog = next(item for item in kernel_extensions.tool_catalogs if item.name == "assistant")
    reserved = kernel_extensions.session_kinds["assistant"].reserved_tools
    assert {tool.id for tool in catalog.tools()} == reserved


def _without_plugin(dropped):
    registry = KernelExtensions()
    for plugin in kernel_plugins.production_extensions().plugins:
        if plugin.name != dropped:
            registry.add(type(plugin)())
    return registry


@pytest.mark.parametrize("dropped, role", [
    ("billing", "model meter"),
    ("assistant", "Task hold check"),
    ("memory.cleanup", "transient memory output"),
    ("memory.cleanup", "memory_forget"),
    ("sandbox", "resource fence"),
    ("trajectory", "turn observer"),
    ("trajectory", "call wrapper"),
    ("tool.builtin", "built-in tool catalogue"),
    ("notifications", "notices of waiting cards"),
    ("tool.products", "desktop takeover"),
    ("light.prompt", "persona"),
    ("project", "project brief"),
    ("platform.tool_packs", "general tool packs"),
    ("video", "video tool pack"),
    ("image", "paid image effect reconciler"),
    ("trends", "the trends tools"),
    ("publish", "the publishing tools"),
    ("autopilot", "the marketing automation tools"),
])
def test_a_registry_without_a_required_plugin_does_not_start(dropped, role):
    with pytest.raises(RuntimeError, match=role):
        kernel_plugins.verify(_without_plugin(dropped))


@pytest.mark.parametrize("slot, name, role", [
    ("run_participants", "assistant.control", "Task run participant"),
    ("run_participants", "assistant.report_stop", "report stop"),
    ("run_participants", "notifications.runs", "notices of finished runs"),
    ("question_interactions", "assistant.requests", "part in durable questions"),
    ("question_interactions", "video.review_quote", "server price"),
    ("question_interactions", "notifications.questions", "notices of waiting cards"),
    ("approval_interactions", "assistant.permission_requests", "durable permission requests"),
    ("approval_interactions", "notifications.approvals", "notices of waiting approvals"),
    ("answer_interpreters", "assistant.placement", "answer interpreters"),
    ("recovery_hooks", "billing.image_settlements", "delivered image charges"),
    ("tool_wrappers", "assistant.budget.deadline", "tool stages"),
    ("agent_choices", "assistant.plans", "plan decision"),
    ("follow_throughs", "assistant.follow_through", "follow-through"),
    ("tool_restrictions", "assistant.task_recovery", "tool restrictions"),
])
def test_a_role_a_plugin_stopped_registering_is_caught(slot, name, role):
    """The review's probe: verify passed without the assistant's run participant and question interaction.

    Roles are checked by name, so it does not help that another plugin's
    registration still fills the same slot (the run participants, the
    question and approval interactions, the interpreters, the wrappers).
    """
    registry = kernel_plugins.production_extensions()
    kept = tuple(item for item in getattr(registry, slot) if item.name != name)
    assert len(kept) == len(getattr(registry, slot)) - 1
    setattr(registry, slot, kept)
    with pytest.raises(RuntimeError, match=role):
        kernel_plugins.verify(registry)


@pytest.mark.parametrize("kind", ["plan_exit", "memory_forget", "cron_create"])
def test_the_continuations_the_products_tools_ask_for_are_required(kind):
    registry = kernel_plugins.production_extensions()
    registry.question_continuations = {key: value for key, value in registry.question_continuations.items()
                                       if key != kind}
    with pytest.raises(RuntimeError, match=kind):
        kernel_plugins.verify(registry)


def test_missing_transaction_or_misplaced_recovery_registration_refuses_startup():
    from agent.extensions.contracts import RecoveryPhase
    from agent.extensions.inbox import TurnResult

    registry = kernel_plugins.production_extensions()
    del registry.inbox_handlers[TurnResult]
    with pytest.raises(RuntimeError, match="transaction handlers"):
        kernel_plugins.verify(registry)

    registry = kernel_plugins.production_extensions()
    early = registry.recovery_groups.pop(RecoveryPhase.BEFORE_DRIVER)
    registry.recovery_groups[RecoveryPhase.BEFORE_INBOX_WAKE] += early
    with pytest.raises(RuntimeError, match="before-wake recovery"):
        kernel_plugins.verify(registry)


def test_an_extra_voice_verifier_refuses_production_startup():
    from agent.extensions.contracts import InboxSubscription
    from agent.extensions.inbox import VoiceInput

    registry = kernel_plugins.production_extensions()
    verifier, = registry.inbox_handlers[VoiceInput]
    registry.add_inbox_handler(VoiceInput, InboxSubscription("custom.voice", verifier.apply_locked))
    with pytest.raises(RuntimeError, match="transaction handlers"):
        kernel_plugins.verify(registry)


@pytest.mark.parametrize("name,method", [
    ("builtin", "tools"), ("builtin", "patch_targets"),
    ("skill", "tools"), ("skill", "scope"), ("skill", "listing"), ("skill", "from_snapshot"), ("skill", "deferred_description"),
    ("mcp", "tools"), ("mcp", "discover"), ("mcp", "resource_tool"), ("mcp", "resource_subject"),
    ("light", "tools"), ("light", "turn_workflow"), ("light", "fallback_workflow"), ("light", "session_title"),
    ("light", "use_asset_references"), ("video", "activity_reader"),
    ("image", "check_batch"), ("image", "batch_guidance"),
])
def test_production_catalogues_require_the_methods_the_kernel_calls(monkeypatch, name, method):
    registry = kernel_plugins.production_extensions()
    catalog = next(item for item in registry.tool_catalogs if item.name == name)
    monkeypatch.delattr(type(catalog), method)
    with pytest.raises(RuntimeError, match=rf"{name}\.{method}"):
        kernel_plugins.verify(registry)


def test_production_catalogue_methods_must_be_callable(monkeypatch):
    registry = kernel_plugins.production_extensions()
    builtin = next(item for item in registry.tool_catalogs if item.name == "builtin")
    monkeypatch.setattr(builtin, "patch_targets", "unsupported")
    with pytest.raises(RuntimeError, match=r"builtin\.patch_targets"):
        kernel_plugins.verify(registry)


def test_third_party_catalogues_only_providing_tools_still_start():
    class ThirdParty:
        name = "third_party"

        def tools(self):
            return []

    registry = kernel_plugins.production_extensions()
    registry.add_tool_catalog(ThirdParty())
    assert kernel_plugins.verify(registry) is registry


def test_production_requires_the_task_participant_to_read_its_continuations(monkeypatch):
    registry = kernel_plugins.production_extensions()
    participant = next(item for item in registry.run_participants if item.name == "assistant.control")
    monkeypatch.setattr(participant, "read_continuation", None)
    with pytest.raises(RuntimeError, match="Task run participant"):
        kernel_plugins.verify(registry)


def test_the_memory_feature_stays_optional():
    """MemoryCleanup carries what must keep running; nothing only MemoryPlugin registers is required."""
    registry = _without_plugin("memory")
    assert "memory_proposal" not in registry.question_continuations
    assert kernel_plugins.verify(registry) is registry


def _uninstalled():
    return ext.use(ext._UNINSTALLED)


def test_lookups_that_only_observe_still_answer_without_a_registry():
    from agent import recording

    with _uninstalled():
        assert recording.enabled("u1") is False
        assert ext.extensions().model_meter is None


async def test_continuation_lookup_requires_an_explicitly_installed_registry():
    with _uninstalled(), pytest.raises(KernelExtensionsNotInstalled, match="Run continuation lookup"):
        await ext.read_run_continuation(None, "session", "run", 1)
    with ext.use(None):
        assert await ext.read_run_continuation(None, "session", "run", 1) is None


async def test_a_model_call_is_refused_without_a_registry():
    with _uninstalled():
        with pytest.raises(KernelExtensionsNotInstalled, match="A model call"):
            await ext.start_model_meter(model_id="openai/gpt-4o", session_id="s1", user_id="u1",
                                        message_id=None, kind="chat")


async def test_a_deliberately_empty_kernel_runs_model_calls_unmetered():
    with ext.use(None):
        assert await ext.start_model_meter(model_id="openai/gpt-4o", session_id="s1", user_id="u1",
                                           message_id=None, kind="chat") is None


async def test_an_agent_turn_is_refused_without_a_registry():
    from agent.loop import run_loop

    with _uninstalled():
        with pytest.raises(KernelExtensionsNotInstalled, match="An agent turn"):
            await run_loop("s1", "u1")


async def test_a_session_is_not_created_without_a_registry():
    """Without the plugins a session would get no creation participants and its paid tools no hold."""
    from session.session import create_session

    with _uninstalled():
        with pytest.raises(KernelExtensionsNotInstalled, match="Creating a session"):
            await create_session(user_id="u1", workspace_id="w1")


async def test_the_light_samples_script_installs_the_production_registry(monkeypatch):
    """The script creates sessions and calls paid tool bodies directly, so it installs what main.py does."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    try:
        import light_samples
    finally:
        sys.path.pop(0)
    installed = []

    class Stop(Exception):
        pass

    async def account(username):
        installed.append(ext.require_installed("The script's first query"))
        raise Stop
    monkeypatch.setattr(sys, "argv", ["light_samples.py", "--user", "samples"])
    monkeypatch.setattr(light_samples, "_account", account)
    monkeypatch.setattr("db.base.init_engine", lambda *args, **kwargs: None)
    monkeypatch.setattr("cache.redis_cache.RedisCache", lambda url: object())
    monkeypatch.setattr("cache.set_cache", lambda cache: None)
    with _uninstalled(), pytest.raises(Stop):
        await light_samples.main()
    names = [[item.name for item in registry.run_participants] for registry in installed]
    assert names == [[item.name for item in kernel_plugins.production_extensions().run_participants]]


def test_the_built_in_tools_are_not_registered_from_an_empty_catalogue(monkeypatch):
    from tool import registry

    monkeypatch.setattr(registry, "_tools", {})
    with _uninstalled():
        with pytest.raises(KernelExtensionsNotInstalled, match="built-in tools"):
            registry.register_builtin_tools(load_custom=False)
    assert registry._tools == {}
