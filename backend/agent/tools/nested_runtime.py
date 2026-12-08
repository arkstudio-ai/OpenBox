"""The single lifecycle gateway for tool calls nested inside another tool.

Top-level model calls are scheduled by :mod:`agent.processor`.  Composite
tools (currently ``batch``) used to jump directly from the registry to
``ToolInfo.execute``.  That bypassed durable ToolParts, ordered permission
preparation, request tracing, terminal events, and generation-fenced commits.

``NestedToolRuntime`` reuses the exact staged :class:`ToolHooks` contract.  It
prepares calls in request order, overlaps only explicitly parallel-safe bodies,
and commits their independent ToolParts in request order.  The outer composite
tool remains one provider result while every nested side effect has its own
durable identity and recovery state.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Sequence

from agent.tools.result_metadata import ToolDispatchOutcome
from agent.tools.scheduler import ScheduledToolCall, ToolCallPreparation, run_ordered_tool_calls
from models.message import ToolPartData, ToolStatus
from tool.framework.tool import ToolContext, ToolInfo, ToolResult


log = logging.getLogger(__name__)

_NESTED_BINDING_DIGEST = hashlib.sha256(
    b"openbox:nested-tool-runtime:v1"
).hexdigest()


@dataclass
class _NestedCall:
    tool_id: str
    args: dict[str, Any]
    part: ToolPartData
    tool: ToolInfo | None
    hook_prepared: Any = None
    direct_result: ToolResult | None = None
    hook_outcome: Any = None
    persisted: bool = False
    committed: bool = False
    timeout_seconds: float = 600.0
    recovery_code: str | None = None


def _call_id(ctx: ToolContext, parent_part_id: str, index: int) -> str:
    # The parent call/slot owns identity across Driver recovery. A changed
    # tool or arguments at the same slot must conflict, not create a new call.
    seed = f"{ctx.session_id}\0{ctx.message_id}\0{parent_part_id}\0{index}"
    return f"nested_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:48]}"


def _blocked(title: str, output: str, code: str) -> ToolResult:
    return ToolResult(
        title=title,
        output=output,
        metadata={"error": True, "blocked": True, "failure_code": code},
    )


def batch_child_rejection(tool_id, args, available_tools, tool) -> ToolResult | None:
    """Check the frozen child identity before either batch dispatcher admits it."""
    from agent.extensions import transient_operation

    if tool_id == "batch":
        return _blocked("Recursive batch blocked", "Cannot recursively call the batch tool.", "nested_batch_recursion")
    if available_tools is not None and tool_id not in available_tools:
        return _blocked("Nested tool unavailable", f"Tool '{tool_id}' is not available to the current agent.",
                        "nested_tool_unavailable")
    if transient_operation(tool_id, {"input": args}):
        return _blocked("Nested source read unavailable",
                        "Call memory and task reads directly so their temporary results retain authorization and version checks.",
                        "nested_source_read")
    if tool is None:
        return _blocked("Nested tool not found", f"Tool '{tool_id}' was not found.", "nested_tool_not_found")
    if tool.parallel_safe is False:
        guidance = " Use computer(action='batch', actions=[...]) for ordered desktop actions." if tool_id == "computer" else ""
        return _blocked("Unsafe parallel tool blocked",
                        f"Tool '{tool_id}' is not safe for parallel execution.{guidance}", "nested_tool_not_parallel_safe")
    return None


class NestedToolRuntime:
    """One call-local nested scheduler bound to an existing ``ToolHooks``."""

    def __init__(self, hooks: Any, ctx: ToolContext):
        self.hooks = hooks
        self.ctx = ctx
        self.parent_part_id = ctx.part_id
        binding = ctx._step_tool_binding
        self._lookup = binding.execution_lookup if binding is not None else ctx._tool_execution_lookup

    async def _finalize(self, prepared, outcome):
        try:
            return await self.hooks.finalize_execute(prepared, outcome)
        finally:
            # Generic hooks merge the completed call id into their shared
            # context. A nested call must retain its parent's durable slot.
            self.ctx.part_id = self.parent_part_id

    async def _save(self, call: _NestedCall, *, is_new: bool) -> None:
        from session.session import save_part

        await save_part(
            call.part,
            is_new=is_new,
            user_id=self.ctx.user_id or "default",
            run_fence=self.ctx.run_fence,
        )

    def _new_call(self, index, tool_id, args):
        call_id = _call_id(self.ctx, self.parent_part_id, index)
        if self._lookup is None:
            from tool.framework.registry import get_tool
            tool = get_tool(tool_id)
        else:
            tool = self._lookup.get(tool_id)
        return _NestedCall(tool_id, dict(args), tool=tool, part=ToolPartData(
            id="part_" + call_id.removeprefix("nested_"), tool=tool_id, status=ToolStatus.PENDING,
            input=dict(args), call_id=call_id, canonical_tool_id=tool_id, wire_tool_name=tool_id,
            provider_binding_digest=_NESTED_BINDING_DIGEST, provider_dialect="nested", stream_seq=index,
            session_id=self.ctx.session_id, message_id=self.ctx.message_id,
        ))

    async def _claim_slot(self, call: _NestedCall) -> None:
        from db.base import get_db_session
        from db.models.part import Part

        await self.ctx.assert_run_current()
        async with get_db_session(read_only=True) as db:
            previous = await db.get(Part, call.part.id)
        if previous is not None:
            await self._restore_slot(call, previous)
        if not call.committed:
            await self._save(call, is_new=previous is None)
            call.persisted = True

    async def _restore_slot(self, call: _NestedCall, previous) -> None:
        from agent.effect_ledger import EffectConflictError, request_hash
        from session.tool_part_identity import tool_part_identity_values

        if (previous.user_id != self.ctx.user_id or previous.session_id != self.ctx.session_id
                or previous.message_id != self.ctx.message_id or previous.type != "tool"
                or request_hash(previous.data.get("input")) != request_hash(call.args)
                or previous.data.get("call_id") != call.part.call_id
                or any(getattr(previous, key) != value
                    for key, value in tool_part_identity_values(call.part).items())):
            raise EffectConflictError("Nested call conflicts with its original slot")
        # Only recovery writes this marker after proving the body never started.
        # Tool-supplied failure codes and historical unknown outcomes cannot reopen a slot.
        from session.agent_event_log import TOOL_NOT_STARTED
        if (previous.data.get("status") == ToolStatus.ERROR
                and (previous.data.get("metadata") or {}).get("recovery_code") == TOOL_NOT_STARTED):
            return
        if previous.data.get("status") in {ToolStatus.COMPLETED, ToolStatus.ERROR}:
            call.direct_result = ToolResult(title=previous.data.get("title") or "",
                output=previous.data.get("output") or previous.data.get("error") or "",
                metadata={**(previous.data.get("metadata") or {}),
                    "error": previous.data.get("status") == ToolStatus.ERROR})
            call.persisted = call.committed = True
            metadata = call.direct_result.metadata
            if not (metadata.get("outcome_unknown") or metadata.get("pending")
                    or metadata.get("recovery_code") == "tool_outcome_unknown"):
                return
        if previous.data.get("status") == ToolStatus.RUNNING:
            # The original attempt may already have submitted an external
            # effect. Leave its durable status intact during readmission.
            call.part.status = ToolStatus.RUNNING
            call.persisted = True
        if call.committed or call.part.status == ToolStatus.RUNNING:
            receipt = await self._interrupted_receipt(call)
            if receipt is not None:
                if call.direct_result and call.direct_result.metadata.get("interrupted_batch"):
                    receipt.metadata["interrupted_batch"] = True
                await self._save_result(call, receipt)
            elif call.direct_result is None:
                call.direct_result = _blocked("Earlier dispatch pending reconciliation",
                    "This call already started. Its outcome is unknown. Do not retry automatically.",
                    "nested_outcome_unknown")
                call.direct_result.metadata.update(outcome_unknown=True, do_not_retry=True)
                call.committed = True  # Fenced recovery still owns the running slot.

    async def _prepare(self, call: _NestedCall) -> None:
        if call.committed:
            return
        await self._claim_slot(call)
        if call.committed:
            return
        tool = call.tool
        call.direct_result = batch_child_rejection(call.tool_id, call.args, self.ctx.available_tools, tool)
        if call.direct_result is not None:
            return
        from tool.framework.tool import tool_body_timeout
        call.timeout_seconds = tool_body_timeout(tool, call.args, self.ctx)

        call.hook_prepared = await self.hooks.prepare_execute(
            call.tool_id,
            tool.execute,
            call.args,
            self.ctx,
            part_id=call.part.id,
            isolate_context=True,
            tool=tool,
            # The parent's trace call id is its part id (dispatch_execute).
            parent_call_id=self.parent_part_id or None,
        )
        if call.hook_prepared.blocked_result is not None:
            call.direct_result = call.hook_prepared.blocked_result

    async def _dispatch(self, call: _NestedCall) -> _NestedCall:
        async def mark_running():
            call.part.status = ToolStatus.RUNNING
            await self._save(call, is_new=False)

        call.hook_prepared.before_dispatch = mark_running
        call.hook_outcome = await self.hooks.dispatch_execute(call.hook_prepared)
        return call

    async def _timed_out(self, call, timeout):
        call.hook_outcome = await self.hooks.timeout_execute(call.hook_prepared, timeout)
        if call.part.status == ToolStatus.PENDING:
            from session.agent_event_log import TOOL_NOT_STARTED
            call.recovery_code = TOOL_NOT_STARTED
            call.hook_outcome.result.metadata.update(outcome_unknown=False, do_not_retry=False)
        return call

    async def _aborted_before_dispatch(self, call):
        if not call.persisted:
            await self._claim_slot(call)
        if not call.committed and call.direct_result is None:
            if call.hook_prepared is not None:
                await self.hooks.abandon_execute(call.hook_prepared)
                call.hook_prepared = None
            call.direct_result = _blocked("Tool call aborted before dispatch",
                                          "Tool call aborted before dispatch.", "aborted_before_dispatch")
        return call

    def _scheduled_call(self, call, commit):
        async def prepare():
            if call.direct_result is not None:
                return ToolCallPreparation.ready(call)
            return ToolCallPreparation.dispatch(partial(self._dispatch, call))

        return ScheduledToolCall(
            prepare=prepare, commit=commit,
            parallel_safe=lambda: getattr(call.tool, "parallel_safe", False) is True,
            aborted_before_dispatch=partial(self._aborted_before_dispatch, call),
            body_timeout=lambda: call.timeout_seconds, timed_out=partial(self._timed_out, call),
        )

    async def _commit(self, call: _NestedCall) -> ToolResult:
        await self.ctx.assert_run_current()
        if call.committed:
            return call.direct_result
        result = call.direct_result
        if call.hook_prepared is not None:
            if result is not None:
                # Permission/policy rejection still receives the same terminal
                # event and cleanup boundary as an executor failure.

                hook_outcome = ToolDispatchOutcome(
                    result,
                    terminal_event="error",
                    terminal_error=result.output,
                )
                result = await self._finalize(
                    call.hook_prepared, hook_outcome,
                )
            else:
                result = await self._finalize(
                    call.hook_prepared, call.hook_outcome,
                )
        if result is None:  # defensive: every prepared slot must terminate
            result = ToolResult(
                title=f"Error in {call.tool_id}",
                output="Nested tool produced no terminal result.",
                metadata={"error": True, "failure_code": "nested_missing_result"},
            )

        await self._save_result(call, result)
        return result

    async def _save_result(self, call: _NestedCall, result: ToolResult) -> None:
        from agent.tools.result_metadata import persisted_tool_metadata

        failed = bool(result.metadata.get("error") or result.metadata.get("blocked"))
        call.part.status = ToolStatus.ERROR if failed else ToolStatus.COMPLETED
        call.part.output = result.output
        call.part.title = result.title
        call.part.error = result.output if failed else None
        call.part.metadata = persisted_tool_metadata(result.metadata, call.tool)
        if call.recovery_code:
            call.part.metadata["recovery_code"] = call.recovery_code
        await self._save(call, is_new=False)
        call.direct_result = result
        call.committed = True

    async def _interrupted_receipt(self, call):
        read_receipt = getattr(call.tool, "interrupted_receipt", None)
        if read_receipt is None:
            return None
        try:
            return await read_receipt(call.args, self.ctx, call.part.id)
        except Exception as exc:
            log.warning("Interrupted %s receipt unavailable: %s", call.tool_id, type(exc).__name__)
            return None

    async def _close_interrupted(self, calls: Sequence[_NestedCall], *, batch: bool = False) -> None:
        from session.agent_event_log import RECOVERY_ERRORS, TOOL_NOT_STARTED, TOOL_OUTCOME_UNKNOWN

        for call in calls:
            if call.hook_prepared is not None:
                await self.hooks.abandon_execute(call.hook_prepared)
            if not call.persisted or (call.committed and call.hook_outcome is None):
                continue
            try:
                result = call.direct_result or (call.hook_outcome.result if call.hook_outcome else None)
                started = call.part.status == ToolStatus.RUNNING
                if result is None and started:
                    result = await self._interrupted_receipt(call)
                if result is None:
                    code = TOOL_OUTCOME_UNKNOWN if started else TOOL_NOT_STARTED
                    call.recovery_code = code
                    result = ToolResult(title="Tool outcome unknown" if started else "Tool call not started",
                        output=RECOVERY_ERRORS[code], metadata={"error": True, "failure_code": code,
                            "outcome_unknown": started, "do_not_retry": started})
                # Paid adapters can correlate a later model call with this interrupted batch.
                if batch:
                    result.metadata["interrupted_batch"] = True
                await self._save_result(call, result)
                if call.hook_prepared is not None and call.hook_prepared.running_event_open:
                    await self._finalize(call.hook_prepared, ToolDispatchOutcome.for_result(result))
            except Exception as exc:
                # An expired fence leaves the slot with run-scoped tail repair.
                log.warning("Interrupted child %s deferred to recovery: %s", call.part.id, type(exc).__name__)

    async def execute_sequence(
        self,
        invocations: Sequence[tuple[str, dict[str, Any]]],
        *,
        continue_after: Callable[[ToolResult], bool],
        dispatch_scope: Callable,
    ) -> list[ToolResult]:
        """Authorize every child, then run dependent children in order.

        A trusted composite supplies its completion predicate and dispatch
        resource scope. Child arguments and durable slots are fixed before
        any body is dispatched; neither stdout nor a child result can name a
        new command or grant authority. Unlike batch, a failed prerequisite
        prevents every later body from running.
        """
        calls: list[_NestedCall] = []
        results: list[ToolResult] = []
        try:
            for index, (tool_id, args) in enumerate(invocations):
                await self.ctx.assert_run_current()
                call = self._new_call(index, tool_id, args)
                calls.append(call)
                await self._prepare(call)

            # Refusal of even the observation child must precede the action.
            # Replayed completed children retain their original terminal data.
            denied = any(call.direct_result is not None and not continue_after(call.direct_result)
                         for call in calls)
            if denied:
                for call in calls:
                    if call.direct_result is None:
                        call.direct_result = _blocked("Sequence not started",
                            "Another required child was refused or previously failed. No remaining action was sent.",
                            "nested_sequence_not_started")
                    results.append(await self._commit(call))
                return results

            if self.ctx.abort.is_set():
                raise asyncio.CancelledError
            async with dispatch_scope():
                for call in calls:
                    if self.ctx.abort.is_set():
                        raise asyncio.CancelledError
                    if results and not continue_after(results[-1]):
                        call.direct_result = _blocked("Sequence stopped",
                            "The preceding action did not return a complete successful result. "
                            "Inspect current state before a new action; it was not replayed.",
                            "nested_sequence_stopped")
                    elif call.direct_result is None:
                        deadline = asyncio.timeout(call.timeout_seconds)
                        try:
                            async with deadline:
                                await self._dispatch(call)
                        except TimeoutError:
                            if not deadline.expired():
                                raise
                            await self._timed_out(call, call.timeout_seconds)
                    results.append(await self._commit(call))
            return results
        except BaseException:
            await self._close_interrupted(calls)
            raise

    async def execute_batch(
        self,
        invocations: Sequence[tuple[str, dict[str, Any]]],
    ) -> list[ToolResult]:
        """Return one result per child for callers consuming individual slots."""
        outcome = await self.dispatch_batch(invocations)
        return [outcome for _ in invocations] if isinstance(outcome, ToolResult) else outcome

    async def dispatch_batch(
        self, invocations: Sequence[tuple[str, dict[str, Any]]],
    ) -> ToolResult | list[ToolResult]:
        """Return a whole-batch rejection or the ordered results of its durable slots."""
        from tool.framework.batch import check_batch_children
        rejected = check_batch_children(invocations, self._lookup)
        if rejected is not None:
            recovered = await self._resume_rejected_batch(invocations)
            return recovered if recovered is not None else rejected
        return await self._run_batch(self._batch_slots(invocations))

    def _batch_slots(self, invocations):
        return [self._new_call(index, name, args) for index, (name, args) in enumerate(invocations)]

    async def _resume_rejected_batch(self, invocations) -> list[ToolResult] | None:
        """Only new slots need admission. Restored slots retain their identity and receipt."""
        from sqlalchemy import select
        from db.base import get_db_session
        from db.models.part import Part
        from tool.framework.batch import check_batch_children

        await self.ctx.assert_run_current()
        calls = self._batch_slots(invocations)
        async with get_db_session(read_only=True) as db:
            rows = await db.scalars(select(Part).where(
                Part.id.in_([call.part.id for call in calls]),
                Part.session_id == self.ctx.session_id, Part.user_id == self.ctx.user_id,
                Part.message_id == self.ctx.message_id))
            previous = {row.id: row for row in rows}
        if not previous:
            return None
        for call in calls:
            if call.part.id in previous:
                await self._restore_slot(call, previous[call.part.id])
        pending = [(call.tool_id, call.args) for call in calls if not call.committed]
        if len(pending) == len(calls):
            return None
        if pending:
            rejected = check_batch_children(pending, self._lookup)
            if rejected is not None:
                return [call.direct_result if call.committed else rejected for call in calls]
        return await self._run_batch(calls)

    async def _run_batch(self, calls: list[_NestedCall]) -> list[ToolResult]:
        from tool.framework.batch import batch_counts, batch_progress
        results = []

        async def commit(call):
            result = await self._commit(call)
            results.append(result)
            progress = batch_progress(batch_counts(results, len(calls)))
            await self.ctx.update_output(f"{progress}.\n{result.title}\n{result.output[-1000:]}")

        try:
            # Complete ordered authorization before sending any child's side effect.
            for call in calls:
                if self.ctx.abort.is_set():
                    break
                await self._prepare(call)
            if any(not call.committed and call.direct_result is not None for call in calls):
                for call in calls:
                    if call.direct_result is None and call.hook_prepared is not None:
                        await self.hooks.abandon_execute(call.hook_prepared)
                        call.hook_prepared = None
                        call.direct_result = _blocked("Batch not authorized",
                            "A child failed preflight. No new batch tool was dispatched.", "batch_not_authorized")
            await run_ordered_tool_calls([self._scheduled_call(call, commit) for call in calls], self.ctx.abort,
                                         cancel_on_failure=True)
            return results
        except BaseException:
            await self._close_interrupted(calls, batch=True)
            raise
