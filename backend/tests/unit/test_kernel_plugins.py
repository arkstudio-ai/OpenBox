"""The production plugin list is one list, checked at startup, and the kernel never runs without one.

Before this, the registry defaulted to empty and every lookup quietly answered
"nothing registered": a process that forgot to install it ran model calls
unmetered, turns without Task holds and assistant sessions as plain ones.
"""
import re

import pytest

import kernel_plugins
from agent import extensions as ext
from agent.extensions import KernelExtensions, KernelExtensionsNotInstalled


def _plugin_names(registry):
    return [plugin.name for plugin in registry.plugins]


def test_the_production_list_has_every_required_registration():
    registry = kernel_plugins.production_extensions()
    assert registry.missing_required() == []
    assert kernel_plugins.verify(registry) is registry
    assert {plugin.name for plugin in registry.plugins} - registry.required_plugins == {"memory"}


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
                           tool.plane, tool.sandbox_required, tool.parallel_safe)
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
    """The production list without ``dropped``, every other plugin added as production adds it."""
    production = kernel_plugins.production_extensions()
    registry = KernelExtensions()
    for plugin in production.plugins:
        if plugin.name != dropped:
            registry.add(type(plugin)(), required=plugin.name in production.required_plugins)
    return registry


def _rendered_without(monkeypatch, dropped):
    from scripts import kernel_docs

    registry = _without_plugin(dropped)
    monkeypatch.setattr(kernel_plugins, "production_extensions", lambda: registry)
    return kernel_docs.render_required_registrations()


@pytest.mark.parametrize("dropped, registration", [
    ("billing", "`model_meter`：`billing.usage_meter`"),
    ("assistant", "`hold_checks`：`assistant.scheduling`"),
    ("memory.cleanup", "`transient_outputs`：`memory.transient_reads`"),
    ("sandbox", "`tool_wrappers`：`sandbox.resource_scope`"),
    ("trajectory", "`recorder`：`TrajectoryRecorder`"),
    ("tool.builtin", "`mcp`（`scope` `bind` `resource_tool`）"),
    ("notifications", "`notifications.questions`"),
    ("tool.products", "`desktop_takeover`"),
    ("light.prompt", "`light.persona`"),
    ("project", "`project.brief`"),
    ("platform.tool_packs", "`platform.delivery`"),
    ("video", "`video_model_switch`"),
    ("image", "`image_gen`（`reconcile`）"),  # Light names image_gen too, as a question tool
    ("trends", "`tool_catalogs`：`trends`"),
    ("publish", "`publish.douyin`"),
    ("autopilot", "`tool_catalogs`：`autopilot`"),
])
def test_dropping_a_required_plugin_changes_the_committed_table(monkeypatch, dropped, registration):
    """Dropping a plugin from the list removes its row, so the page check fails until review sees it."""
    from scripts import kernel_docs

    committed = kernel_docs.PLUGIN_PAGE.read_text(encoding="utf-8")
    assert f"| `{dropped}` |" in committed and registration in committed
    table = _rendered_without(monkeypatch, dropped)
    assert f"| `{dropped}` |" not in table and registration not in table
    assert not kernel_docs.is_current(kernel_docs.PLUGIN_PAGE)


def test_a_required_plugin_that_registers_nothing_refuses_startup():
    class Empty:
        name = "empty"

        def register(self, registry):
            pass

    registry = kernel_plugins.production_extensions().add(Empty(), required=True)
    with pytest.raises(RuntimeError, match="required plugin 'empty'"):
        kernel_plugins.verify(registry)


def test_a_required_plugin_whose_only_part_is_its_lifecycle_counts():
    """Like assets/plugin.py: a startup check and a worker, nothing registered."""
    registry = kernel_plugins.production_extensions()
    assert "assets" in registry.required_plugins
    assert not [item for item in registry.registrations if item.plugin == "assets"]
    assert registry.missing_required() == []


@pytest.mark.parametrize("slot, name", [
    ("run_participants", "assistant.control"),
    ("run_participants", "assistant.report_stop"),
    ("run_participants", "notifications.runs"),
    ("question_interactions", "assistant.requests"),
    ("question_interactions", "video.review_quote"),
    ("question_interactions", "notifications.questions"),
    ("approval_interactions", "assistant.permission_requests"),
    ("approval_interactions", "notifications.approvals"),
    ("answer_interpreters", "assistant.placement"),
    ("recovery_hooks", "billing.image_settlements"),
    ("tool_wrappers", "assistant.budget.deadline"),
    ("agent_choices", "assistant.plans"),
    ("follow_throughs", "assistant.follow_through"),
    ("tool_restrictions", "assistant.task_recovery"),
])
def test_a_registration_a_plugin_stopped_making_is_caught(slot, name):
    """The review's probe: verify passed without the assistant's run participant and question interaction.

    Registrations are checked by slot and name, so it does not help that another
    plugin's registration still fills the same slot (the run participants, the
    question and approval interactions, the interpreters, the wrappers).
    """
    registry = kernel_plugins.production_extensions()
    kept = tuple(item for item in getattr(registry, slot) if item.name != name)
    assert len(kept) == len(getattr(registry, slot)) - 1
    setattr(registry, slot, kept)
    with pytest.raises(RuntimeError, match=re.escape(f"{slot} '{name}'")):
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
    with pytest.raises(RuntimeError, match="'TurnResult: assistant.task_result'"):
        kernel_plugins.verify(registry)

    registry = kernel_plugins.production_extensions()
    early = registry.recovery_groups.pop(RecoveryPhase.BEFORE_DRIVER)
    registry.recovery_groups[RecoveryPhase.BEFORE_INBOX_WAKE] += early
    with pytest.raises(RuntimeError, match="'BEFORE_DRIVER: resource_leases_held'"):
        kernel_plugins.verify(registry)


def test_an_extra_voice_verifier_refuses_production_startup():
    from agent.extensions.contracts import InboxSubscription
    from agent.extensions.inbox import VoiceInput

    registry = kernel_plugins.production_extensions()
    verifier, = registry.inbox_handlers[VoiceInput]
    with pytest.raises(ValueError, match="one recording verifier, 'assistant.voice'"):
        registry.add_inbox_handler(VoiceInput, InboxSubscription("custom.voice", verifier.apply_locked))


def test_settlement_participants_have_one_registration_entry():
    from agent.extensions import IncompleteRegistration, Settlement
    from agent.extensions.contracts import InboxSubscription

    async def settled(db, settlement):
        return None

    registry = KernelExtensions()
    with pytest.raises(IncompleteRegistration, match="add_settlement_participant"):
        registry.add_inbox_handler(Settlement, InboxSubscription("custom.settled", settled))
    assert registry.settlement_participants == ()


@pytest.mark.parametrize("name,method", [
    ("skill", "scope"), ("skill", "bind"), ("skill", "deferred_description"),
    ("mcp", "scope"), ("mcp", "bind"), ("mcp", "resource_tool"),
    ("light", "turn_workflow"), ("light", "fallback_workflow"), ("light", "session_title"),
    ("light", "use_asset_references"), ("video", "activity_reader"),
    ("image", "check_batch"), ("image", "batch_guidance"),
])
def test_production_catalogues_keep_the_optional_methods_the_kernel_calls(monkeypatch, name, method):
    """A required registration includes the optional methods it implemented when it was added."""
    registry = kernel_plugins.production_extensions()
    catalog = next(item for item in registry.tool_catalogs if item.name == name)
    monkeypatch.delattr(type(catalog), method)
    with pytest.raises(RuntimeError, match=rf"tool_catalogs '{name}' with [^(]*\b{method}\b"):
        kernel_plugins.verify(registry)


def test_production_catalogue_methods_must_be_callable(monkeypatch):
    registry = kernel_plugins.production_extensions()
    mcp = next(item for item in registry.tool_catalogs if item.name == "mcp")
    monkeypatch.setattr(mcp, "resource_tool", "unsupported")
    with pytest.raises(RuntimeError, match=r"tool_catalogs 'mcp' with [^(]*\bresource_tool\b"):
        kernel_plugins.verify(registry)


def test_third_party_catalogues_only_providing_tools_still_start():
    class ThirdParty:
        name = "third_party"

        def tools(self):
            return []

    registry = kernel_plugins.production_extensions()
    registry.add_tool_catalog(ThirdParty())
    assert kernel_plugins.verify(registry) is registry


def test_a_scoped_catalogue_names_the_tools_it_binds_and_checks_its_scope():
    from agent.extensions import IncompleteRegistration

    class Unscoped:
        name = "unscoped"

        def tools(self):
            return []

        async def bind(self, tools, step):
            return tools

    with pytest.raises(IncompleteRegistration, match="defines bind without tool_ids, scope"):
        KernelExtensions().add_tool_catalog(Unscoped())


async def test_the_kernel_binds_any_scoped_catalogue_and_strips_what_it_adds(monkeypatch):
    """The kernel finds a scoped catalogue by its bind, not its name: a third party's binds like Skill's and MCP's."""
    from pydantic import BaseModel

    from agent.agent import AgentDef
    from agent.extensions import use
    from agent.tools.resolution import resolve_step_tools
    from permission.permission import Rule
    from tool.framework import registry as tools
    from tool.framework.tool import ToolInfo, ToolResult

    class Params(BaseModel):
        pass

    async def execute(args, ctx):
        return ToolResult(title="ok")

    seen = {}

    class Directory:
        name = "third_party"
        tool_ids = frozenset()

        def tools(self):
            return []

        def scope(self, scope_key, user_id, project_id, workdir):
            return "scope of " + user_id

        async def bind(self, step_tools, step):
            seen.update(scope=step.scope, before=list(step_tools))
            return {**step_tools, **{name: ToolInfo(id=name, parameters=Params, description=name, execute=execute)
                                     for name in ("lookup", "erase")}}

    registry = kernel_plugins.production_extensions()
    registry.add_tool_catalog(Directory())
    rules = [Rule(permission=name, pattern="*", action="deny") for name in ("read", "erase")]
    with use(registry):
        monkeypatch.setattr(tools, "_tools", {})
        tools.register_builtin_tools(load_custom=False)
        step = await resolve_step_tools(AgentDef(name="build", description="test", tools=["bash", "read"]),
                                        None, rules, user_id="owner")
    # It binds the permitted tools, and the rules strip what it added.
    assert seen == {"scope": "scope of owner", "before": ["bash"]}
    assert list(step) == ["bash", "lookup"]


def test_production_requires_the_task_participant_to_read_its_continuations(monkeypatch):
    registry = kernel_plugins.production_extensions()
    participant = next(item for item in registry.run_participants if item.name == "assistant.control")
    monkeypatch.setattr(participant, "read_continuation", None)
    with pytest.raises(RuntimeError, match=r"run_participants 'assistant.control' with [^(]*read_continuation"):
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
