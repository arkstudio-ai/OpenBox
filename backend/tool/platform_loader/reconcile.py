"""Stage, activate and retire platform tools without interrupting active calls."""
from __future__ import annotations

import asyncio
from pathlib import Path

from core.log import create_logger
from tool.framework.tool import ToolInfo
from tool.platform_loader.lifecycle import PluginGeneration

log = create_logger("tool.registry")


async def _dispose_generations(generations: list[PluginGeneration]) -> None:
    """Dispose generations independently so one broken cleanup cannot leak peers."""
    from tool.framework.registry import platform_plugin_import_guard

    for generation in generations:
        with platform_plugin_import_guard():
            errors = await generation.dispose()
        if errors:
            log.warning(
                "Platform plugin '%s' disposed with %s cleanup error(s)",
                generation.name,
                len(errors),
            )


async def _dispose_generations_before_cancelling(
    generations: list[PluginGeneration],
) -> None:
    """Do not orphan retired code if the reconcile caller is cancelled."""
    if not generations:
        return
    task = asyncio.create_task(_dispose_generations(generations))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # The registry pointer may already exclude these generations.  Finish
        # ownership cleanup before propagating cancellation to the caller.
        await task
        raise


async def reconcile_platform_plugins(
    workspace_root: Path | None = None,
) -> bool:
    """Transactionally reconcile trusted plugins against the live registry.

    Import, validation and asynchronous setup all finish before one CAS pointer
    swap publishes the new tool set.  Failed replacements preserve an intact,
    collision-free last-known-good generation.  Retired generations reject
    new pins, drain existing calls, then release effects/modules in reverse
    dependency/activation order.
    """
    from tool.framework import registry

    from tool.platform_loader.discovery import (
        PlatformPluginError,
        discover_plugin_manifests,
        order_plugin_manifests,
        platform_plugin_fingerprint,
        stage_platform_plugin_generation,
    )

    root = (workspace_root or Path.cwd()).absolute()
    async with registry._platform_reconcile_lock:
        try:
            manifests = discover_plugin_manifests(root)
            ordered = order_plugin_manifests(manifests)
        except PlatformPluginError:
            log.error(
                "Invalid platform plugin graph; retained last-known-good generations",
                exc_info=True,
            )
            return False

        # Built-in registration is copy-on-write.  A rare concurrent register
        # invalidates this snapshot and causes a clean restage/retry.
        for _attempt in range(3):
            expected_tools, expected_loaded = registry.platform_snapshot()

            owned_live: dict[str, ToolInfo] = {}
            intact_by_name: dict[str, bool] = {}
            for name, generation in expected_loaded.items():
                intact = all(
                    expected_tools.get(tool_id) is tool
                    for tool_id, tool in generation.tools
                )
                intact_by_name[name] = intact
                for tool_id, tool in generation.tools:
                    if expected_tools.get(tool_id) is tool:
                        owned_live[tool_id] = tool
            base_tools = {
                tool_id: tool
                for tool_id, tool in expected_tools.items()
                if owned_live.get(tool_id) is not tool
            }
            reserved_ids = set(base_tools)
            next_loaded: dict[str, PluginGeneration] = {}
            staged_new: list[PluginGeneration] = []
            desired_names = {manifest.name for manifest in ordered}
            can_retain_complete_lkg = (
                set(expected_loaded).issubset(desired_names)
                and all(intact_by_name.values())
            )
            retain_complete_lkg = False

            for manifest in ordered:
                owned = expected_loaded.get(manifest.name)
                selected: PluginGeneration | None = None
                try:
                    manifest_digest, source_digest = platform_plugin_fingerprint(manifest)
                except Exception:
                    log.warning(
                        "Failed to fingerprint platform plugin '%s'",
                        manifest.name,
                        exc_info=True,
                    )
                    manifest_digest = source_digest = ""

                if (
                    owned is not None
                    and intact_by_name.get(manifest.name, False)
                    and owned.manifest_digest == manifest_digest
                    and owned.source_digest == source_digest
                    and owned.dependencies == manifest.dependencies
                    and owned.dependency_generation_ids == tuple(
                        (
                            dependency,
                            next_loaded[dependency].generation_id,
                        )
                        for dependency in manifest.dependencies
                        if dependency in next_loaded
                    )
                    and all(
                        dependency in next_loaded
                        for dependency in manifest.dependencies
                    )
                    and not reserved_ids.intersection(owned.as_dict())
                ):
                    selected = owned
                else:
                    missing_runtime_dependencies = [
                        dependency
                        for dependency in manifest.dependencies
                        if dependency not in next_loaded
                    ]
                    try:
                        if missing_runtime_dependencies:
                            raise PlatformPluginError(
                                "dependency failed to activate: "
                                + ", ".join(missing_runtime_dependencies)
                            )
                        selected = await stage_platform_plugin_generation(
                            manifest,
                            reserved_ids=reserved_ids,
                            dependencies=next_loaded,
                        )
                    except Exception:
                        log.warning(
                            "Failed to stage platform plugin '%s'",
                            manifest.name,
                            exc_info=True,
                        )
                        owned_tools = owned.as_dict() if owned is not None else {}
                        if (
                            owned is not None
                            and can_retain_complete_lkg
                            and not reserved_ids.intersection(owned_tools)
                        ):
                            # Dependency generations form one ownership graph.
                            # If a replacement inside that graph fails, keep the
                            # complete previously committed graph instead of
                            # publishing a new provider while silently dropping
                            # its dependent's LKG.
                            retain_complete_lkg = True
                            log.warning(
                                "Retained complete last-known-good platform plugin graph after '%s' failed",
                                manifest.name,
                            )
                            break
                        if (
                            owned is not None
                            and intact_by_name.get(manifest.name, False)
                            and not reserved_ids.intersection(owned_tools)
                            and all(
                                dependency in next_loaded
                                for dependency in owned.dependencies
                            )
                            and owned.dependency_generation_ids == tuple(
                                (
                                    dependency,
                                    next_loaded[dependency].generation_id,
                                )
                                for dependency in owned.dependencies
                            )
                        ):
                            selected = owned
                            log.warning(
                                "Retained last-known-good platform plugin '%s'",
                                manifest.name,
                            )
                        else:
                            selected = None
                    else:
                        staged_new.append(selected)

                if selected is None:
                    continue
                selected_tools = selected.as_dict()
                collisions = reserved_ids.intersection(selected_tools)
                if collisions:
                    staged_match = next(
                        (item for item in staged_new if item is selected),
                        None,
                    )
                    if staged_match is not None:
                        staged_new = [
                            item for item in staged_new if item is not staged_match
                        ]
                        await _dispose_generations_before_cancelling([selected])
                    log.warning(
                        "Platform plugin '%s' conflicts with higher-priority tools: %s",
                        manifest.name,
                        ", ".join(sorted(collisions)),
                    )
                    continue
                next_loaded[manifest.name] = selected
                reserved_ids.update(selected_tools)

            if retain_complete_lkg:
                await _dispose_generations_before_cancelling(
                    list(reversed(staged_new))
                )
                return True

            next_plugin_tools = {
                tool_id: tool
                for generation in next_loaded.values()
                for tool_id, tool in generation.tools
            }
            next_tools = {**base_tools, **next_plugin_tools}
            next_generation_objects = {id(item) for item in next_loaded.values()}
            retiring = [
                generation
                for generation in reversed(tuple(expected_loaded.values()))
                if id(generation) not in next_generation_objects
            ]

            cas_succeeded = registry.publish_platform_snapshot(
                expected_tools, expected_loaded, next_tools, next_loaded, retiring,
            )
            if not cas_succeeded:
                await _dispose_generations_before_cancelling(
                    list(reversed(staged_new))
                )
                continue

            await _dispose_generations_before_cancelling(retiring)
            removed_names = set(expected_loaded) - set(next_loaded)
            for removed_name in sorted(removed_names):
                log.info("Unloaded platform plugin '%s'", removed_name)
            for name, generation in next_loaded.items():
                log.info(
                    "Active platform plugin '%s' version=%s generation=%s tools=%s legacy=%s",
                    name,
                    generation.version,
                    generation.generation_id,
                    len(generation.tools),
                    generation.legacy,
                )
            log.info(
                "Platform plugin reconcile complete: %s generation(s), %s tool(s)",
                len(next_loaded),
                len(next_plugin_tools),
            )
            return True

        log.error("Platform plugin registry CAS failed after three retries")
        return False


async def shutdown_platform_plugins() -> None:
    """Unpublish, drain and dispose every platform generation."""
    from tool.framework import registry

    async with registry._platform_reconcile_lock:
        while True:
            tools, loaded = registry.platform_snapshot()
            retiring = list(reversed(tuple(loaded.values())))
            owned = {tool_id: tool for generation in retiring for tool_id, tool in generation.tools}
            remaining = {name: tool for name, tool in tools.items() if owned.get(name) is not tool}
            if registry.publish_platform_snapshot(tools, loaded, remaining, {}, retiring):
                break
        await _dispose_generations_before_cancelling(retiring)
