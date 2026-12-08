"""Start a woken turn's memory recall when its input is claimed.

Between claiming a turn's input and reaching its own recall, a woken run
reserves, loads the conversation and prepares its first step. Recall (the
routing call and retrieval) runs during that time instead. The run adopts the
early recall only when it would ask exactly the same question (text, recent
exchange, scope, run and model); otherwise the early one is dropped and the run
recalls as before, so the result never differs from recalling in the run.

The kernel calls ``start`` through ``memory.turn_context.MemoryRecall.claimed``
(``agent.extensions.ContextProvider``); the run's own recall and its adoption
of the early one are in ``memory.turn_context.MemoryRecallRun``.
"""
import asyncio
from dataclasses import dataclass
import time
from typing import Any

from core.log import create_logger

log = create_logger("memory.recall_ahead")

# An unclaimed early recall outlives its turn only briefly, and only so many.
MAX_AGE_SECONDS = 120.0
MAX_ENTRIES = 64


@dataclass(frozen=True)
class RecallInputs:
    """Everything a turn's recall depends on; equal inputs give the same recall."""
    query: str
    recent: tuple[tuple[str, str], ...]
    user_id: str
    workspace_id: str
    project_id: str | None
    include_all_projects: bool
    run_id: str
    model_id: str
    # A validated same-turn proposal, not a cached packet or permission. Its
    # identity participates in prefetch adoption just like the human input.
    preparation: str | None = None


@dataclass
class _Early:
    started: float
    inputs: RecallInputs | None = None
    task: asyncio.Task | None = None


_early: dict[tuple[str, str], _Early] = {}


def nothing_to_recall(query: str, user_id: str, config) -> bool:
    """Whether a turn has no text of its own for the router and the search.

    A newest user message with only synthetic text (a cron prompt, a plan
    accept or reject) gives the query "". The legacy recall asks the router
    for it and then refuses the empty search ("query must not be empty"), so
    the step's recall failed: the model got no memory and lost the legacy user
    context, with a warning, a router call and debug-run rows on every step.
    Such a turn skips the router and the search and contributes what that
    failure did. Semantic recall reads an empty query without failing, and
    with routing off the legacy path calls neither; both are left as they are.
    """
    return (not query.strip() and not config.enabled("semantic_recall", user_id)
            and config.enabled("route_jev", user_id))


def recall_inputs(session, user_message, history, *, user_id: str, assistant_scope: bool,
                  run_id: str, model_id: str) -> RecallInputs:
    from agent.context.request_messages import _recent_exchange, _visible_text
    from memory.dialogue_read import completed_plan
    return RecallInputs(
        query=_visible_text(user_message),
        recent=tuple((item["role"], item["text"]) for item in _recent_exchange(history, user_message.id)),
        user_id=user_id, workspace_id=session.workspace_id,
        project_id=None if assistant_scope else session.project_id,
        include_all_projects=assistant_scope, run_id=run_id, model_id=model_id,
        preparation=completed_plan(history, session_id=session.id, turn_id=user_message.id),
    )


async def recall(inputs: RecallInputs, *, session_id: str, turn_id: str, config) -> dict[str, Any]:
    """The turn's memory context for these inputs (the run's own recall uses this too)."""
    if config.enabled("semantic_recall", inputs.user_id):
        from memory.packet import TurnContext, ReadBudget, prepare_context, prepare_on_demand
        # prepare_context validates identity, membership and the owned session
        # in its first transaction. Do not perform the same preflight twice.
        bundle = await prepare_context(TurnContext(user_id=inputs.user_id, workspace_id=inputs.workspace_id,
            project_id=inputs.project_id, include_all_projects=inputs.include_all_projects,
            query=inputs.query, entry="assistant" if inputs.include_all_projects else "chat",
            session_id=session_id, turn_id=turn_id,
            recent_context=tuple({"role": role, "text": text} for role, text in inputs.recent)), config)
        if inputs.preparation is not None and bundle["_turn"].deferred_read:
            from memory.dialogue_read import DialogueReadPlan
            budget = ReadBudget()
            prepared = await prepare_on_demand(bundle["_turn"], budget, config,
                plan=DialogueReadPlan.model_validate_json(inputs.preparation), model=inputs.model_id)
            return {**prepared, "_read_budget": budget}
        return bundle
    from db.base import get_db_session
    from memory.orchestrator import run_memory_context
    from memory.policy import resolve_access_scope
    async with get_db_session() as db:
        scope = await resolve_access_scope(db, user_id=inputs.user_id, workspace_id=inputs.workspace_id,
            project_id=inputs.project_id, include_all_projects=inputs.include_all_projects)
    bundle = await run_memory_context(
        inputs.query, scope, config, session_id=session_id, turn_id=turn_id,
        input_metadata={"run_id": inputs.run_id, "main_model": inputs.model_id},
        recent_context=[{"role": role, "text": text} for role, text in inputs.recent])
    bundle["_access_scope"] = scope
    return bundle


def start(lease, batch) -> None:
    """Begin the claimed turn's recall in the background (best effort)."""
    message_ids = [receipt.message_id for receipt in batch.receipts if receipt.message_id]
    if not message_ids:
        return
    _prune()
    key = (lease.session_id, message_ids[-1])
    if key in _early:
        return
    entry = _Early(started=time.monotonic())
    from agent.timing import create_dependency_task
    entry.task = create_dependency_task(_recall_claimed(entry, lease, message_ids[-1]),
                                        name=f"recall-ahead:{lease.session_id}")
    # Unused or failed, it must not leave an unread exception behind.
    entry.task.add_done_callback(lambda done: done.cancelled() or done.exception())
    _early[key] = entry


async def _recall_claimed(entry: _Early, lease, message_id: str) -> dict[str, Any] | None:
    from agent.agent import get_agent
    from agent.context.pressure import _find_pending_compaction
    from agent.extensions.runs import choose_agent
    from agent.turn_state import resolve_agent_name
    from billing.partner import follows_partner_route, resolve_partner_turn
    from core.config import PRODUCT_CHAT_MODEL, get_config
    from db.base import get_db_session
    from db.models.session import Session
    from memory.session_policy import memory_isolated
    from session.agent_event_log import load_canonical_model_surface
    config = get_config()
    user_id = lease.user_id
    if not config.memory.enabled("retrieval_v2", user_id):
        return None
    async with get_db_session() as db:
        session = await db.get(Session, lease.session_id)
    if session is None or session.user_id != user_id:
        return None
    assistant_scope = session.kind == "assistant"
    if memory_isolated(session) and not assistant_scope:
        return None
    # Read only: the run repairs the tail itself; any difference in the recent
    # exchange just means the run will not adopt this recall.
    surface = await load_canonical_model_surface(lease.session_id, user_id=user_id, repair_tail=False)
    history = list(surface.messages)
    user_message = next((message for message in history if message.id == message_id), None)
    if user_message is None:
        return None
    model_id = PRODUCT_CHAT_MODEL
    if await follows_partner_route(session):
        parent_model, parent_variant = resolve_partner_turn(session.model, session.variant, config)
        agent_name = resolve_agent_name(user_message, session, is_child=bool(session.parent_id))
        agent = get_agent(await choose_agent(session, user_message.id) or agent_name)
        model_id, _ = resolve_partner_turn(user_message.model or parent_model, user_message.variant or parent_variant,
                                           config, agent_model=agent.model)
        pending = _find_pending_compaction(history)
        if pending and getattr(pending[0], "model", None):
            message = pending[0]
            model_id, _ = resolve_partner_turn(message.model, getattr(message, "variant", None), config,
                                               stored_compaction=True)
    entry.inputs = recall_inputs(session, user_message, history, user_id=user_id,
        assistant_scope=assistant_scope, run_id=lease.run_id, model_id=model_id)
    if nothing_to_recall(entry.inputs.query, user_id, config.memory):
        return None
    return await recall(entry.inputs, session_id=lease.session_id, turn_id=message_id, config=config.memory)


def adopt(session_id: str, message_id: str, inputs: RecallInputs) -> asyncio.Task | None:
    """The early recall for this turn if it asked the same question, else None (and it is dropped)."""
    entry = _early.pop((session_id, message_id), None)
    if entry is None or entry.task is None:
        return None
    task = entry.task
    if entry.inputs != inputs or task.cancelled() or (task.done() and task.exception() is not None):
        task.cancel()
        return None
    return task


def discard(session_id: str) -> None:
    """Drop this session's unadopted early recalls (its run has ended)."""
    for key in [key for key in _early if key[0] == session_id]:
        entry = _early.pop(key)
        if entry.task is not None:
            entry.task.cancel()


def _prune() -> None:
    now = time.monotonic()
    stale = [key for key, entry in _early.items() if now - entry.started > MAX_AGE_SECONDS]
    excess = max(0, len(_early) - len(stale) - MAX_ENTRIES + 1)
    stale += [key for key in _early if key not in stale][:excess]
    for key in stale:
        entry = _early.pop(key)
        if entry.task is not None:
            entry.task.cancel()
