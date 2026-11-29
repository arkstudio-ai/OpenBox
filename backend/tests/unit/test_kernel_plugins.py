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


@pytest.mark.parametrize("dropped, role", [
    ("billing", "model meter"),
    ("assistant", "Task hold check"),
    ("memory.cleanup", "transient memory output"),
    ("sandbox", "resource fence"),
    ("trajectory", "turn observer"),
    ("tool.builtin", "built-in tool catalogue"),
])
def test_a_registry_without_a_required_plugin_does_not_start(dropped, role):
    registry = KernelExtensions()
    for plugin in kernel_plugins.production_extensions().plugins:
        if plugin.name != dropped:
            registry.add(type(plugin)())
    with pytest.raises(RuntimeError, match=role):
        kernel_plugins.verify(registry)


def _uninstalled():
    return ext.use(ext._UNINSTALLED)


def test_lookups_that_only_observe_still_answer_without_a_registry():
    from agent import recording

    with _uninstalled():
        assert recording.enabled("u1") is False
        assert ext.extensions().model_meter is None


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


def test_the_built_in_tools_are_not_registered_from_an_empty_catalogue(monkeypatch):
    from tool import registry

    monkeypatch.setattr(registry, "_tools", {})
    with _uninstalled():
        with pytest.raises(KernelExtensionsNotInstalled, match="built-in tools"):
            registry.register_builtin_tools(load_custom=False)
    assert registry._tools == {}
