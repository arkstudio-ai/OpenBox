"""Assistant scanners and their position relative to Driver recovery and Inbox wakes."""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agent.extensions.contracts import RecoveryPhase
from core.log import create_logger

log = create_logger("assistant.recovery")


@dataclass(frozen=True, slots=True)
class Scanner:
    name: str
    recover: Callable[[], Awaitable[int]]


async def expired_resources():
    from assistant.resource_control import expire_leases
    return await expire_leases()


async def results_and_continuations():
    from assistant.delivery import recover_assistant_results
    changed = await recover_assistant_results()
    try:
        from assistant.continuation import recover_continuations
        return changed + await recover_continuations()
    except Exception:
        # Result delivery already committed. Preserve its count even when the
        # subsequent continuation scan will have to run again on the next pass.
        log.exception("Assistant continuation recovery deferred")
        return changed


async def controls():
    from assistant.control import recover_controls
    changed, runs = await recover_controls()
    return changed + len(runs)


async def resource_commands():
    from assistant.resource_commands import recover_resource_commands
    return await recover_resource_commands()


async def legacy_permissions():
    from assistant.events import close_legacy_permission_requests
    return await close_legacy_permission_requests()


async def event_projections():
    from assistant.events import recover_event_projections
    return await recover_event_projections()


SCANNERS = (
    (RecoveryPhase.BEFORE_DRIVER, Scanner("resource_leases_held", expired_resources)),
    (RecoveryPhase.BEFORE_INBOX_WAKE, Scanner("assistant_results_recovered", results_and_continuations)),
    (RecoveryPhase.BEFORE_INBOX_WAKE, Scanner("assistant_controls_recovered", controls)),
    (RecoveryPhase.BEFORE_INBOX_WAKE, Scanner("resource_commands_recovered", resource_commands)),
    (RecoveryPhase.BEFORE_INBOX_WAKE, Scanner("assistant_permissions_closed", legacy_permissions)),
    (RecoveryPhase.BEFORE_INBOX_WAKE, Scanner("assistant_events_projected", event_projections)),
)


def register_recovery(registry) -> None:
    for phase, scanner in SCANNERS:
        registry.add_recovery_hook(scanner, phase=phase)
