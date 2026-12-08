"""Skill sources and the ordered list every registry is assembled from.

A source registers a factory with ``register_provider``.
``create_default_skill_registry`` (skill/provider.py) calls the factories in
registration order for each registry it builds: the host registry and each
sandbox's (``skill_registry_for``). A factory gets the sandbox the registry
serves (None for the host registry) and the providers made before it for that
registry, and returns a provider, or None when it has nothing there.

The production plugins register the standard sources when they are assembled
(tool/catalogs/builtin.py). A registration reaches registries built after it;
a registry already cached on a sandbox keeps the providers it was built with.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from skill.registry import SkillProvider

__all__ = ["SkillProviderFactory", "provider_factories", "register_provider"]

SkillProviderFactory = Callable[[Any, tuple[SkillProvider, ...]], SkillProvider | None]

_factories: list[SkillProviderFactory] = []


def register_provider(create: SkillProviderFactory) -> Callable[[], None]:
    """Add ``create`` after the factories already registered; returns the call that removes it.

    Registering the same factory again keeps its place: every test, and every
    process that assembles the production plugins more than once, repeats the
    standard registration.
    """
    if create not in _factories:
        _factories.append(create)

    def unregister() -> None:
        if create in _factories:
            _factories.remove(create)

    return unregister


def provider_factories() -> tuple[SkillProviderFactory, ...]:
    """The registered factories, in registration order."""
    return tuple(_factories)
