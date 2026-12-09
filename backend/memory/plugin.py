"""Long-term memory as kernel plugins (docs/KERNEL_DSH_COMPARISON_20261128.md 9.1).

Stage one moved the wiring, prompt sections, tools and recovery; stages two
and three (docs/kernel-refactor/memory-stage2-3.md) moved the rest, so the
kernel imports nothing from ``memory``. The entry point registers two units
into ``agent.extensions.KernelExtensions``:

- ``MemoryCleanup`` carries the obligations that never stop with the feature
  (9.1 rule 7, 4bb0d546:docs/LONG_TERM_MEMORY_IMPLEMENTATION.md "遗忘语义"): the index
  worker delivers DELETE/REVOKE outbox events whatever the rollout flags,
  reconciles pending deletions, expires memories and purges expired debug
  snapshots; the document worker finishes removing deleted files' originals.
  It also closes the pooled provider clients at shutdown.
  It also applies a forget the user confirmed on a card (``memory_forget``),
  the persistent session isolation (``MemoryIsolation``), the rule that memory
  reads keep only references in shared history (``MemoryTransientReads``) and
  the settlement-time receipt with its paused-saving mark (``MemorySettlement``).
- ``MemoryPlugin`` is the feature: the prompt sections, the six memory tools
  and their pre-call check, extraction-job recovery, the extraction, Wiki and
  Wiki organization workers, the read-transport warm-up, the memory routes,
  the proposal card's continuation (``memory_proposal``), applied in the
  caller's transaction as before (memory/continuations.py), per-turn recall
  with its read scope (``memory.turn_context.MemoryRecall``) and the same-turn
  re-read of memory tool results (``MemoryToolProjection``).

Leaving ``MemoryPlugin`` out keeps every obligation running: isolated sessions
still get no memory capability, saved and replayed memory reads still carry
references only, and paused saving is still recorded at settlement.

Every method resolves the memory function when it is called, as the kernel's
and the entry point's call sites did, so the same function runs with the same
arguments in the same order (and a test that patches the function still
reaches it).
"""
from __future__ import annotations

import asyncio

from core.log import create_logger
# The handlers import the memory functions they call only when they run.
from memory.continuations import MemoryForgetContinuation, MemoryProposalContinuation
# Dependency-free (memory/transient_tools.py): chat persistence reads it on every part.
from memory.transient_tools import COVERED_TOOL_IDS

log = create_logger("memory.plugin")
# These lines kept the loggers they had at their kernel call sites.
_loop_log = create_logger("agent.loop")
_recovery_log = create_logger("agent.recovery_service")

#: Agents whose system prompt carries the memory sections (the build agent and
#: the plan agent sharing its prompt).
PROMPT_AGENTS = frozenset({"build", "plan"})


# ---------------------------------------------------------------------------
# Prompt sections (agent.extensions.PromptSection)
# ---------------------------------------------------------------------------


class MemoryUseGuidance:
    """The shared evidence contract: policy, not a remembered fact.

    It also applies to later tool reads and to empty prefetch results, so it
    renders whenever the session may use memory at all.
    """

    name = "memory.use_guidance"
    order = 400  # after the account identity, before the project brief

    async def render(self, request) -> str | None:
        if request.memory_isolated or not request.user_id or request.agent_name not in PROMPT_AGENTS:
            return None
        from memory.presentation import MEMORY_USE_GUIDANCE
        return MEMORY_USE_GUIDANCE


class AutomaticSavingGuidance:
    """Saving happens after every turn; a model "remember" call adds nothing.

    It promises "我会记住" only where turns are learned from
    (``memory.session_policy.memory_extraction_eligible``): a top-level normal
    session. A scheduled run (``cron``) and a Task child (a frozen subagent or
    a subagent preset, never the base prompt) are not; a ``/v1`` session is
    memory-isolated.
    """

    name = "memory.automatic_saving"
    order = 410

    async def render(self, request) -> str | None:
        # The loop always states the kind; an assembly that does not is a plain chat's.
        if (request.memory_isolated or not request.user_id or request.agent_name not in PROMPT_AGENTS
                or request.session_kind not in (None, "normal") or not request.base_prompt):
            return None
        from memory.jobs import automatic_saving
        if not automatic_saving(request.user_id):
            return None
        from memory.presentation import AUTOMATIC_SAVING_GUIDANCE
        return AUTOMATIC_SAVING_GUIDANCE


class UserMemoryContext:
    """Creator memory, the last part: the most volatile piece stays after the cached prefix.

    Only the legacy path renders it (the loop sets ``include_user_memory`` when
    per-turn recall is off); recall itself rides on the newest user message
    and is not a prompt section. It is ``TransientText``: a request records
    which memories it showed, never their text.
    """

    name = "memory.user_context"
    order = 900  # after the project brief

    async def render(self, request) -> str | None:
        if not (request.include_user_memory and request.user_id and request.agent_name in PROMPT_AGENTS):
            return None
        try:
            from memory.context import assemble_user_context
            memory_args = {"user_id": request.user_id, "project_id": request.project_id or None}
            if request.workspace_id:
                memory_args["workspace_id"] = request.workspace_id
            assembled = await assemble_user_context(**memory_args)
            if assembled["context"]:
                from memory.turn_context import recalled
                return recalled("<user_memory>\n" + assembled["context"] + "\n</user_memory>",
                                assembled.get("references", ()))
        except Exception as e:
            _loop_log.debug(f"Could not assemble user memory context: {e}")
        return None


# ---------------------------------------------------------------------------
# Tool pack (agent.extensions.ToolPack)
# ---------------------------------------------------------------------------


class MemoryTools:
    """The six memory tools, which of them a step may use, and the memory pre-call check."""

    name = "memory"
    capability = "memory"

    @property
    def withholds(self) -> frozenset[str]:
        """Every id ``admit`` may withhold, the assistant's two memory reads included."""
        from memory.tools import (MEMORY_ASSISTANT_TOOL_IDS, MEMORY_PREPARE_TOOL_IDS, MEMORY_TOOL_IDS,
                                  MEMORY_WRITE_TOOL_IDS)
        return MEMORY_TOOL_IDS | MEMORY_WRITE_TOOL_IDS | MEMORY_PREPARE_TOOL_IDS | MEMORY_ASSISTANT_TOOL_IDS

    def tools(self):
        from memory import tools as memory_tools
        return {tool.id: tool for tool in (
            memory_tools.memory_prepare_tool, memory_tools.memory_search_tool,
            memory_tools.memory_read_sources_tool, memory_tools.memory_read_more_tool,
            memory_tools.current_task_state_tool, memory_tools.memory_forget_tool,
        )}

    def admit(self, tools, *, user_id):
        """Withhold the memory tools (the assistant's two memory reads included) the flags turn off."""
        from memory.tools import (MEMORY_ASSISTANT_TOOL_IDS, MEMORY_PREPARE_TOOL_IDS, MEMORY_TOOL_IDS,
                                  MEMORY_WRITE_TOOL_IDS)
        memory_tool_ids = MEMORY_TOOL_IDS | MEMORY_WRITE_TOOL_IDS | MEMORY_PREPARE_TOOL_IDS | MEMORY_ASSISTANT_TOOL_IDS
        if memory_tool_ids.intersection(tools):
            from core.config import get_config

            memory_config = getattr(get_config(), "memory", None)
            if not memory_config or not memory_config.enabled("retrieval_v2", user_id):
                tools = {tool_id: tool for tool_id, tool in tools.items() if tool_id not in memory_tool_ids}
            elif not (memory_config.enabled("semantic_recall", user_id)
                      and getattr(memory_config, "lazy_read_planning", False)):
                tools = {tool_id: tool for tool_id, tool in tools.items() if tool_id not in MEMORY_PREPARE_TOOL_IDS}
        return tools

    async def before_call(self, tool_id, args, ctx):
        """Memory capabilities run only in a session the persistent isolation policy admits."""
        from memory.session_policy import MEMORY_CAPABILITIES, require_context_memory
        if tool_id in MEMORY_CAPABILITIES and ctx is not None:
            from memory.policy import MemoryAccessDenied
            try:
                await require_context_memory(ctx)
            except MemoryAccessDenied:
                from tool.framework.tool import ToolResult
                return ToolResult(title="Memory unavailable", output="Memory is unavailable for this Session.",
                                  metadata={"blocked": True, "error_code": "memory_scope_unavailable"})
        return None


# ---------------------------------------------------------------------------
# Recovery (agent.extensions.RecoveryHook)
# ---------------------------------------------------------------------------


class ExtractionJobRecovery:
    """Replay durable completion receipts into extraction jobs (``memory.jobs.recover_extraction_jobs``).

    Receipts survive schedule/commit gaps, so this runs on every recovery pass
    whether or not a Driver lease expired. Model calls stay in the extraction
    worker and never hold an Agent execution lease.
    """

    name = "memory.extraction_jobs"

    async def recover(self) -> int:
        try:
            from memory.jobs import recover_extraction_jobs

            return await recover_extraction_jobs(limit=100)
        except Exception as exc:
            _recovery_log.warning("Memory scheduling recovery deferred error_type=%s", type(exc).__name__)
            return 0


# ---------------------------------------------------------------------------
# The memory cards' continuations (agent.extensions.ContinuationHandler)
# ---------------------------------------------------------------------------


class _AskedInItsWorkspace:
    """A memory card is applied in the workspace it was asked in, saved with its continuation."""

    def asked(self, session) -> dict:
        return {"workspace_id": session.workspace_id}


class MemoryForgetCard(_AskedInItsWorkspace, MemoryForgetContinuation):
    """The forget card's continuation, asked from memory_forget's own call."""

    tools = frozenset({"memory_forget"})


class MemoryProposalCard(_AskedInItsWorkspace, MemoryProposalContinuation):
    """The proposal card's continuation: creator_context's propose_memory and the assistant's memory.remember."""

    tools = frozenset({"creator_context", "memory.remember"})


# ---------------------------------------------------------------------------
# Obligations that stay without the feature (registered by MemoryCleanup)
# ---------------------------------------------------------------------------


class MemoryIsolation:
    """The persistent isolation policy (``memory.session_policy.memory_isolated``).

    An isolated session (an assistant-delegated or explicitly isolated chat, or
    the assistant main session) gets no memory capability, and the kernel
    leaves the account identity out of its prompts and suggestions.
    """

    name = "memory.isolation"

    @property
    def withheld(self) -> frozenset[str]:
        from memory.session_policy import MEMORY_CAPABILITIES
        return MEMORY_CAPABILITIES

    def isolated(self, session) -> bool:
        from memory.session_policy import memory_isolated
        return memory_isolated(session)


class MemoryTransientReads:
    """Memory reads keep only references in shared history; their text is read fresh (9.1 rule 6).

    ``operation`` decides what ``session.event_append.strip_memory_text``
    strips and what Batch and nested calls refuse to run; ``guard`` is the
    request serializer's fail-closed check (memory/tool_projection.py). Both
    apply to records saved before the rule, with or without ``MemoryPlugin``.
    ``tool_ids`` are the tools it is asked about (and fails closed for).
    """

    name = "memory.transient_reads"
    # A constant: it is read for every saved and replayed tool part.
    tool_ids = COVERED_TOOL_IDS

    def operation(self, tool, part):
        from memory.transient_tools import memory_operation
        return memory_operation(tool, part)

    def guard(self, part, *, verified):
        from memory.tool_projection import guard_transient_memory_part
        return guard_transient_memory_part(part, allow_revalidated=verified)


class MemorySettlement:
    """Records a completed turn's extraction receipt inside the settlement transaction (9.1 rule 3).

    ``memory.jobs.record_completion_locked`` marks a turn said while saving was
    paused, or one that can never be extracted (no reply text, a revoked
    scope), as never-to-extract in the same transaction, so a later recovery
    pass never selects it again. Registered with the obligations: the receipt and
    its paused mark are written whether or not ``MemoryPlugin`` is registered,
    as before (the function checks the extraction flags itself).
    """

    name = "memory.extraction_receipt"

    async def settled_locked(self, db, settlement) -> None:
        if settlement.turn_completed and settlement.result_message_id is not None:
            # Completion and scheduling are durable under the same Session /
            # Driver fence as Inbox settlement. No model call holds this lease.
            from memory.jobs import record_completion_locked

            await record_completion_locked(
                db, settlement.session, lease=settlement.lease,
                result_message_id=settlement.result_message_id, inbox_rows=settlement.inbox_rows,
            )


# ---------------------------------------------------------------------------
# History projection (agent.extensions.ContextSource), registered by MemoryPlugin
# ---------------------------------------------------------------------------


def _metadata(part):
    return (part.get("metadata") if isinstance(part, dict) else getattr(part, "metadata", None)) or {}


class MemoryToolProjection:
    """Same-turn memory tool results re-read under current permissions; later turns keep citations only.

    A run re-reads an earlier turn's citations once (``MemoryRecallRun`` holds
    them); the current turn's results are re-read for every request.
    """

    name = "memory.tool_projection"

    async def project(self, messages, *, ctx=None, session_id=None, user_id=None, for_compaction=False):
        from memory.tool_projection import revalidate_memory_tool_messages
        if ctx is not None:
            from agent.timing import span as latency_span
            with latency_span("request.memory_tool_authorization"):
                return await revalidate_memory_tool_messages(messages, ctx=ctx, for_compaction=for_compaction)
        # Compaction without loop callbacks: drop temporary memory bodies too.
        from session.session import get_session
        execution = await get_session(session_id, user_id=user_id)
        return await revalidate_memory_tool_messages(
            messages, user_id=user_id, session_id=session_id,
            workspace_id=getattr(execution, "workspace_id", None),
            project_id=getattr(execution, "project_id", None), for_compaction=for_compaction,
        )

    def needs_refresh(self, messages, *, ctx=None) -> bool:
        # With the step's ctx: whether its latest projection re-read memory text
        # of the current turn. An earlier turn's result keeps citations only,
        # re-read once per run, and needs no second rebuild before dispatch.
        if ctx is not None:
            from memory.tool_projection import carries_turn_text
            return carries_turn_text(ctx)
        return any(
            isinstance(_metadata(part), dict) and "transient_memory_refs" in _metadata(part)
            for message in messages for part in message.parts
        )


# ---------------------------------------------------------------------------
# Plugins
# ---------------------------------------------------------------------------


async def _cancel(task) -> None:
    if task is not None:
        task.cancel()
    await asyncio.gather(*([task] if task is not None else []), return_exceptions=True)


class MemoryCleanup:
    """Deletion, revocation and retention work that runs whether or not ``MemoryPlugin`` is registered."""

    name = "memory.cleanup"
    background_services = frozenset({"documents", "memory_index"})

    def __init__(self) -> None:
        self._index_worker = None
        self._document_worker = None

    def register(self, registry) -> None:
        # A forget the user confirmed on a card is a deletion: it is applied
        # with or without the feature plugin (memory/continuations.py).
        registry.add_question_continuation(MemoryForgetCard())
        # Privacy boundaries and the paused-saving record (stage two): they
        # hold for records and sessions that exist whether or not the feature
        # is registered.
        registry.add_context_source(MemoryIsolation())
        registry.add_context_source(MemoryTransientReads())
        registry.add_settlement_participant(MemorySettlement())

    async def start_background(self, app) -> None:
        from core.config import get_config
        from memory.documents.worker import MemoryDocumentWorker
        from memory.outbox import MemoryIndexWorker
        config = get_config()
        self._index_worker = MemoryIndexWorker(config.memory)
        self._document_worker = MemoryDocumentWorker(config.memory)
        self._index_worker.start()
        self._document_worker.start()

    def stop_background(self, app) -> dict:
        stops = {}
        if self._document_worker is not None:
            stops["documents"] = self._document_worker.stop()
        if self._index_worker is not None:
            stops["memory_index"] = self._index_worker.stop()
        return stops

    async def shutdown(self, app) -> None:
        # Workers and agent loops may still own pooled memory requests until
        # they have drained; the entry point calls this after both.
        from memory.providers.common import close_shared_clients
        await close_shared_clients()


class MemoryPlugin:
    """The long-term memory feature."""

    name = "memory"
    background_services = frozenset({"transport_warmup", "wiki", "wiki_organization", "memory_extraction"})

    def __init__(self) -> None:
        self._extraction_worker = None
        self._wiki_worker = None
        self._wiki_organization_worker = None
        self._transport_warmup = None
        self._started = False

    def register(self, registry) -> None:
        for section in (MemoryUseGuidance(), AutomaticSavingGuidance(), UserMemoryContext()):
            registry.add_prompt_section(section)
        registry.add_tool_pack(MemoryTools())
        registry.add_recovery_hook(ExtractionJobRecovery())
        registry.add_question_continuation(MemoryProposalCard())
        # Per-turn recall and the same-turn re-read of memory tool results (stage two).
        from memory.turn_context import MemoryRecall
        registry.add_context_source(MemoryRecall())
        registry.add_context_source(MemoryToolProjection())

    def mount(self, app) -> None:
        """The memory, Wiki and document routes, in the order main.py included them."""
        from api.memory_search import router as memory_search_router
        from api.memory_debug import router as memory_debug_router
        from api.memory_backfill import router as memory_backfill_router
        from memory.wiki.api import router as memory_wiki_router
        from memory.wiki.organization_api import router as wiki_organization_router
        from memory.wiki.exchange_api import router as wiki_exchange_router
        from memory.wiki.workflow_api import router as wiki_workflow_router
        app.include_router(memory_search_router)
        from memory.experience_api import router as memory_experience_router
        app.include_router(memory_experience_router)
        app.include_router(memory_debug_router)
        app.include_router(memory_backfill_router)
        app.include_router(memory_wiki_router)
        from memory.documents.api import router as memory_documents_router
        app.include_router(memory_documents_router)
        app.include_router(wiki_organization_router)
        app.include_router(wiki_exchange_router)
        app.include_router(wiki_workflow_router)
        from api.memories import router as memories_router
        app.include_router(memories_router)

    async def start_background(self, app) -> None:
        from core.config import get_config
        from memory.extraction import MemoryExtractionWorker
        from memory.providers.configured_read import schedule_transport_warmup
        from memory.wiki.organization_worker import WikiOrganizationWorker
        from memory.wiki.worker import MemoryWikiWorker
        config = get_config()
        self._extraction_worker = MemoryExtractionWorker()
        self._wiki_worker = MemoryWikiWorker(config.memory)
        self._wiki_organization_worker = WikiOrganizationWorker(config.memory)
        await self._extraction_worker.start()
        self._wiki_worker.start()
        self._wiki_organization_worker.start()
        # One nonblocking, input-free handshake per process; no model call.
        self._transport_warmup = schedule_transport_warmup(config.memory)
        self._started = True

    def stop_background(self, app) -> dict:
        if not self._started:
            return {}
        return {
            "transport_warmup": _cancel(self._transport_warmup),
            "wiki": self._wiki_worker.stop(),
            "wiki_organization": self._wiki_organization_worker.stop(),
            "memory_extraction": self._extraction_worker.stop(),
        }
