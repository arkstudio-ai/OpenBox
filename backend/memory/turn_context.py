"""Per-turn recall as the kernel's context source (docs/kernel-refactor/memory-stage2-3.md).

``MemoryRecall`` is an ``agent.extensions.ContextSource`` with per-turn input. The agent loop
opens one ``MemoryRecallRun`` per run and calls it where it used to call memory
itself, in the same order and with the same arguments:

- ``prefetch``: as soon as a turn's user message is known, start its recall
  (adopting one ``memory.recall_ahead`` began at the input's claim).
- ``contribute``: await that recall, resolve the access scope, record usage,
  bind the turn's read policy to the step's ``ToolContext``. A failure is
  disclosed, never skipped: with semantic recall the step gets the fail-closed
  packet (read policy ``uncertain``, so the kernel cuts the history, and an
  "unavailable" status the model must tell the user about); the legacy path
  gets a recall block with the same notice and keeps its history
  (``memory.orchestrator.LEGACY_UNAVAILABLE``). The turn's later steps get the
  same disclosure without running the recall on every step: it runs again at
  most ``RECALL_RETRIES`` times, each ``RECALL_RETRY_AFTER`` seconds after the
  last failure, so a passing failure does not cut the history for the rest of
  a long tool turn. A turn with nothing to recall
  (``memory.recall_ahead.nothing_to_recall``) is not a failure and says nothing.
- ``MemoryContribution``: the recall block on the newest user message (never
  saved, never shown to compaction), the account settings in the system
  prompt, the read scope, and the re-authorization before each request is
  frozen and once more close to dispatch.

Every memory function is resolved when it is called, as at the kernel's call
sites, so a test that patches it still reaches it. Lines keep the loggers they
had there.
"""
from __future__ import annotations

from dataclasses import replace
from time import monotonic

from agent.extensions import CONTEXT_FAILURE_STATUS, FULL_HISTORY, ReadScope, TransientText
from core.log import create_logger
from memory.read_contract import set_memory_read_budget, set_memory_turn

_loop_log = create_logger("agent.loop")

#: Read policies under which a turn reads nothing before its newest user message.
HISTORY_CUT_POLICIES = frozenset({"current_only", "no_history", "documents_only", "uncertain"})

#: A turn whose recall failed runs it again at most this many times, each at
#: least this many seconds after the last failure. One recall (routing
#: included) can take 3 s, so not on every step; but its fail-closed packet
#: cuts the history, so not never.
RECALL_RETRIES = 2
RECALL_RETRY_AFTER = 15.0


def recalled(text: str, references) -> TransientText:
    """Recalled memory as request-only text: a request records its digest and these records, not the text."""
    return TransientText(text, dict.fromkeys(
        f"{reference['kind']}:{reference['id']}" + (f"@{reference['revision']}" if reference.get("revision") is not None
                                                     else "")
        for reference in references if reference.get("id")))


def _recall_block(bundle) -> TransientText:
    from memory.orchestrator import render_memory_context
    return recalled(render_memory_context(bundle),
                    [*bundle.get("stable_background", {}).get("items", []), *bundle.get("items", [])])


def _flags(turn) -> tuple[bool, bool]:
    """Whether this run recalls memory for an ordinary session, and for the assistant."""
    from memory.session_policy import memory_isolated
    enabled = bool(turn.user_id and turn.config.memory.enabled("retrieval_v2", turn.user_id))
    return (enabled and not memory_isolated(turn.session), enabled and turn.session.kind == "assistant")


class MemoryContribution:
    """One step's recall: ephemeral input, re-authorized at every request boundary."""

    #: The context source the request record lists the fragment under (``MemoryRecall.name``).
    source = "memory.recall"
    replaces_user_context = True

    def __init__(self, config) -> None:
        self._config = config
        self.bundle = None
        self.scope = None
        self.fragment = ""

    def carries_settings(self) -> bool:
        return bool(self.bundle and self.bundle.get("_semantic_packet"))

    def read_scope(self) -> ReadScope:
        if self.bundle and self.bundle.get("_semantic_packet"):
            policy = self.bundle.get("route", {}).get("read_policy")
            if policy in HISTORY_CUT_POLICIES:
                return ReadScope(history=False, reason=f"read_policy:{policy}")
        return FULL_HISTORY

    def render(self) -> None:
        if self.bundle is not None:
            self.fragment = _recall_block(self.bundle)

    def system(self, parts: list[str]) -> list[str]:
        from memory.orchestrator import apply_settings_system
        return apply_settings_system(parts, self.bundle)

    async def refresh(self) -> None:
        if self.bundle is not None and self.scope is not None:
            from memory.orchestrator import refresh_memory_context
            self.bundle = await refresh_memory_context(self.bundle, self.scope, self._config)
            self.fragment = _recall_block(self.bundle)

    async def verify(self, *, model_id: str, step: int, rebuild) -> None:
        if self.bundle is None or self.scope is None:
            return
        from agent.timing import span as latency_span
        from memory.observability import add_debug_step
        from memory.orchestrator import refresh_memory_context, render_memory_context
        with latency_span("request.memory_authorization"):
            checked_memory = await refresh_memory_context(self.bundle, self.scope, self._config)
        checked_fragment = render_memory_context(checked_memory)
        if checked_fragment != self.fragment:
            await rebuild()
        await add_debug_step(self.bundle.get("run_id"), "model_context", "SUCCEEDED",
            data={"main_model": model_id, "step": step, "items": checked_memory.get("items", []),
                  "stable_background": checked_memory.get("stable_background", {}),
                  "task_state": checked_memory.get("task_state")}, reason_code="final_authorization_check")


class MemoryRecallRun:
    """The recalls of one agent run, by turn (the newest user message's id)."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        # Per-turn recall runs as soon as the turn's user message is known, so
        # its routing call overlaps the tool, budget and prompt preparation
        # instead of preceding the provider request.
        self.prefetches: dict = {}
        self.turn_contexts: dict = {}
        #: Turns whose recall failed: turn id -> (failures, monotonic time of
        #: the last). Their steps get the same notice; the recall runs again
        #: only when ``_recall_due``.
        self.failed_turns: dict = {}
        #: Earlier turns' memory tool results, re-read once in this run
        #: (memory.tool_projection, for MemoryToolProjection).
        self.earlier_turn_reads: dict = {}

    def _recall_due(self, turn_id) -> bool:
        """Whether this turn may run its recall now: first, then after each failure until the retries run out."""
        failed = self.failed_turns.get(turn_id)
        return failed is None or (failed[0] <= RECALL_RETRIES and monotonic() - failed[1] >= RECALL_RETRY_AFTER)

    def prefetch(self, turn) -> None:
        """Start a turn's recall as soon as its user message is known: once, and again when a failed one is due."""
        standard, assistant_scope = _flags(turn)
        user_message = turn.user_message
        if (not (standard or assistant_scope) or user_message.id in self.turn_contexts
                or user_message.id in self.prefetches or not self._recall_due(user_message.id)):
            return
        from memory import recall_ahead
        # Captured now: the step model is resolved later in the step.
        inputs = recall_ahead.recall_inputs(turn.session, user_message, turn.history, user_id=turn.user_id,
            assistant_scope=assistant_scope, run_id=turn.run_id, model_id=turn.model_id)
        if recall_ahead.nothing_to_recall(inputs.query, turn.user_id, turn.config.memory):
            return
        # A woken run may have started exactly this recall when it claimed the input.
        task = recall_ahead.adopt(turn.session_id, user_message.id, inputs)
        if task is None:
            from agent.timing import create_dependency_task
            task = create_dependency_task(recall_ahead.recall(
                inputs, session_id=turn.session_id, turn_id=user_message.id, config=turn.config.memory))
            # A turn that ends before using it must not leave an unread failure.
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        self.prefetches[user_message.id] = task

    async def contribute(self, step) -> MemoryContribution | None:
        """Prepare this turn's memory recall and its read scope."""
        turn, ctx = step.turn, step.ctx
        # Each step has its own ctx; the run's re-reads outlive it.
        from memory.tool_projection import bind_earlier_turn_reads
        bind_earlier_turn_reads(ctx, self.earlier_turn_reads)
        from memory.session_policy import memory_isolated
        memory_config = turn.config.memory
        standard = bool(not memory_isolated(turn.session) and turn.user_id
                        and memory_config.enabled("retrieval_v2", turn.user_id))
        # The personal assistant reads the user's profile and relevant memories
        # every turn, across personal background and owned projects
        # (PERSONAL_ASSISTANT_DESIGN_V2.md 8.2). Its memory tools stay its own.
        assistant_memory = bool(turn.session.kind == "assistant" and turn.user_id
                                and memory_config.enabled("retrieval_v2", turn.user_id))
        if not (standard or assistant_memory):
            return None
        contribution = MemoryContribution(memory_config)
        last_user = turn.user_message
        from agent.context.request_messages import _visible_text
        from memory import recall_ahead
        if recall_ahead.nothing_to_recall(_visible_text(last_user), turn.user_id, memory_config):
            # The contribution its failed recall gave: no recall, and no legacy user context.
            return contribution
        if last_user.id not in self.turn_contexts and not self._recall_due(last_user.id):
            self._fail_closed(contribution, step, assistant_memory)
            return contribution
        try:
            from db.base import get_db_session
            from memory.policy import resolve_access_scope
            first_recall = last_user.id not in self.turn_contexts
            if first_recall:
                prefetch = self.prefetches.pop(last_user.id, None)
                if prefetch is not None:
                    from agent.timing import await_dependency
                    self.turn_contexts[last_user.id] = await await_dependency(prefetch)
                else:
                    from memory import recall_ahead
                    inputs = recall_ahead.recall_inputs(turn.session, last_user, turn.history, user_id=turn.user_id,
                        assistant_scope=assistant_memory, run_id=turn.run_id, model_id=turn.model_id)
                    self.turn_contexts[last_user.id] = await recall_ahead.recall(
                        inputs, session_id=turn.session_id, turn_id=last_user.id, config=memory_config)
            if assistant_memory:
                # A voice turn's read restriction holds for the words it handed over.
                from assistant.projection import voice_read_floor
                self.turn_contexts[last_user.id] = voice_read_floor(self.turn_contexts[last_user.id], last_user)
            contribution.bundle = self.turn_contexts[last_user.id]
            # The trusted preparation result carries its resolved scope.
            # Every provider boundary still reauthorizes it using fresh SQL.
            contribution.scope = contribution.bundle.get("_access_scope")
            if contribution.scope is None:
                async with get_db_session() as memory_db:
                    contribution.scope = await resolve_access_scope(memory_db, user_id=turn.user_id,
                        workspace_id=turn.session.workspace_id,
                        project_id=None if assistant_memory else turn.session.project_id,
                        include_all_projects=assistant_memory)
            scope = contribution.scope
            if first_recall:
                # Once per turn, one transaction for ranking and reply references.
                recalled = self.turn_contexts[last_user.id]
                from memory.recalls import record_usage
                try:
                    await record_usage(user_id=turn.user_id, workspace_id=scope.workspace_id,
                        project_id=scope.project_id,
                        include_all_projects=scope.include_all_projects,
                        session_id=turn.session_id, message_id=last_user.id, bundle=recalled)
                except Exception as recall_exc:  # display/ranking only
                    _loop_log.debug("memory usage not recorded (%s)", type(recall_exc).__name__)
            ctx.memory_debug_run_id = contribution.bundle.get("run_id")
            if contribution.bundle.get("_semantic_packet"):
                from memory.packet import ReadBudget
                budget = contribution.bundle.setdefault("_read_budget", ReadBudget())
                set_memory_read_budget(ctx, budget)
                if contribution.bundle["_turn"].deferred_read and budget.prepared is not None:
                    # Only the memory_prepare implementation can resolve
                    # the entry-bound source. Tool result text/metadata
                    # never supplies a permission or a memory packet.
                    contribution.bundle = {**budget.prepared, "_read_budget": budget}
                    if assistant_memory:
                        from assistant.projection import voice_read_floor
                        contribution.bundle = voice_read_floor(contribution.bundle, last_user)
                    self.turn_contexts[last_user.id] = contribution.bundle
                    ctx.memory_debug_run_id = contribution.bundle.get("run_id")
                    try:
                        from memory.recalls import record as record_recall
                        await record_recall(user_id=turn.user_id, workspace_id=scope.workspace_id,
                            session_id=turn.session_id, message_id=last_user.id, bundle=contribution.bundle)
                    except Exception as recall_exc:
                        _loop_log.debug("deferred recall display unavailable (%s)", type(recall_exc).__name__)
                set_memory_turn(ctx, replace(contribution.bundle["_turn"],
                                             read_policy=contribution.bundle["route"].get("read_policy", "uncertain")))
        except Exception as memory_exc:
            _loop_log.warning("Memory prefetch unavailable (%s: %s)", type(memory_exc).__name__,
                              str(memory_exc)[:200].replace("\n", " "))
            if last_user.id not in self.turn_contexts:
                failures = self.failed_turns.get(last_user.id, (0, 0.0))[0]
                self.failed_turns[last_user.id] = (failures + 1, monotonic())
            self._fail_closed(contribution, step, assistant_memory)
        return contribution

    async def unavailable(self, step, error) -> MemoryContribution | None:
        """The kernel's ``status`` policy: what ``contribute`` gives when its preparation fails."""
        turn = step.turn
        contribution = MemoryContribution(turn.config.memory)
        self._fail_closed(contribution, step, turn.session.kind == "assistant")
        return contribution

    @staticmethod
    def _fail_closed(contribution: MemoryContribution, step, assistant_memory: bool) -> None:
        # Failure is not permission to fall back to unrestricted learned
        # profiles or historical assistant navigation.
        from agent.context.request_messages import _visible_text
        from memory.packet import TurnContext, ReadBudget
        turn, ctx = step.turn, step.ctx
        if not turn.config.memory.enabled("semantic_recall", turn.user_id):
            # The legacy path has no read scope to close: its block only says
            # the lookup failed, and nothing it read is shown or re-authorized.
            from copy import deepcopy
            from memory.orchestrator import LEGACY_UNAVAILABLE
            contribution.bundle, contribution.scope = deepcopy(LEGACY_UNAVAILABLE), None
            return
        read_turn = TurnContext(user_id=turn.user_id, workspace_id=turn.session.workspace_id,
            project_id=None if assistant_memory else turn.session.project_id,
            include_all_projects=assistant_memory, session_id=turn.session_id,
            turn_id=turn.user_message.id, query=_visible_text(turn.user_message))
        set_memory_turn(ctx, read_turn)
        set_memory_read_budget(ctx, ReadBudget())
        contribution.bundle = {"_semantic_packet": True, "_turn": read_turn,
            "route": {"read_policy": "uncertain", "memory_forbidden": True}, "status": "unavailable",
            "items": [], "stable_background": {"items": []}, "settings": {},
            "degraded_reasons": ["read_preparation_failed"], "budget": {}, "known_gaps": []}

    def close(self) -> None:
        self.earlier_turn_reads.clear()
        for pending in self.prefetches.values():
            pending.cancel()
        from memory import recall_ahead
        recall_ahead.discard(self.session_id)


class MemoryRecall:
    """The memory context source. A failed read is disclosed to the user, never skipped."""

    name = "memory.recall"
    failure = CONTEXT_FAILURE_STATUS
    # The recall bounds itself (routing and retrieval time limits in memory/);
    # a kernel limit here would be a behaviour change.
    time_limit = None

    def claimed(self, lease, batch) -> None:
        # Recall runs while the run starts up; the run adopts it if it matches.
        from memory.recall_ahead import start as start_recall
        start_recall(lease, batch)

    def open_run(self, session_id: str) -> MemoryRecallRun:
        return MemoryRecallRun(session_id)
