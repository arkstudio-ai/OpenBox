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
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Sequence

from agent.tools.result_metadata import ToolDispatchOutcome
from agent.tools.scheduler import ScheduledToolCall, ToolCallPreparation, run_ordered_tool_calls
from models.message import ToolPartData, ToolStatus
from tool.framework.tool import ToolContext, ToolResult


_NESTED_BINDING_DIGEST = hashlib.sha256(
    b"openbox:nested-tool-runtime:v1"
).hexdigest()


@dataclass
class _NestedCall:
    tool_id: str
    args: dict[str, Any]
    part: ToolPartData
    hook_prepared: Any = None
    direct_result: ToolResult | None = None
    hook_outcome: Any = None
    persisted: bool = False
    committed: bool = False
    timeout_seconds: float = 600.0


def _call_id(ctx: ToolContext, index: int) -> str:
    # The parent call/slot owns identity across Driver recovery. A changed
    # tool or arguments at the same slot must conflict, not create a new call.
    seed = f"{ctx.session_id}\0{ctx.message_id}\0{ctx.part_id}\0{index}"
    return f"nested_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:48]}"


def _blocked(title: str, output: str, code: str) -> ToolResult:
    return ToolResult(
        title=title,
        output=output,
        metadata={"error": True, "blocked": True, "failure_code": code},
    )


class NestedToolRuntime:
    """One call-local nested scheduler bound to an existing ``ToolHooks``."""

    def __init__(self, hooks: Any, ctx: ToolContext):
        self.hooks = hooks
        self.ctx = ctx
        self.parent_part_id = ctx.part_id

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
        call_id = _call_id(self.ctx, index)
        return _NestedCall(tool_id, dict(args), part=ToolPartData(
            id="part_" + call_id.removeprefix("nested_"), tool=tool_id, status=ToolStatus.PENDING,
            input=dict(args), call_id=call_id, canonical_tool_id=tool_id, wire_tool_name=tool_id,
            provider_binding_digest=_NESTED_BINDING_DIGEST, provider_dialect="nested", stream_seq=index,
            session_id=self.ctx.session_id, message_id=self.ctx.message_id,
        ))

    async def _claim_slot(self, call: _NestedCall) -> None:
        await self.ctx.assert_run_current()
        from agent.effect_ledger import EffectConflictError, request_hash
        from db.base import get_db_session
        from db.models.part import Part
        from session.tool_part_identity import tool_part_identity_values
        async with get_db_session() as db:
            previous = await db.get(Part, call.part.id)
            if previous is not None:
                if (previous.user_id != self.ctx.user_id or previous.session_id != self.ctx.session_id
                        or previous.message_id != self.ctx.message_id or previous.type != "tool"
                        or request_hash(previous.data.get("input")) != request_hash(call.args)
                        or previous.data.get("call_id") != call.part.call_id
                        or any(getattr(previous, key) != value
                            for key, value in tool_part_identity_values(call.part).items())):
                    raise EffectConflictError("Nested call conflicts with its original slot")
                if previous.data.get("status") in {ToolStatus.COMPLETED, ToolStatus.ERROR}:
                    call.direct_result = ToolResult(title=previous.data.get("title") or "",
                        output=previous.data.get("output") or previous.data.get("error") or "",
                        metadata={**(previous.data.get("metadata") or {}),
                            "error": previous.data.get("status") == ToolStatus.ERROR})
                    call.persisted = call.committed = True
                    return
                if previous.data.get("status") == ToolStatus.RUNNING:
                    # The original attempt may already have submitted an external
                    # effect. Leave its durable status intact during readmission.
                    call.part.status = ToolStatus.RUNNING
                    call.persisted = True
                    return
        await self._save(call, is_new=previous is None)
        call.persisted = True

    async def _prepare(self, call: _NestedCall) -> None:
        await self._claim_slot(call)
        if call.committed:
            return
        if call.tool_id == "batch":
            call.direct_result = _blocked(
                "Recursive batch blocked",
                "Cannot recursively call the batch tool.",
                "nested_batch_recursion",
            )
            return
        from agent.extensions import transient_operation
        if transient_operation(call.tool_id, {"input": call.args}):
            call.direct_result = _blocked(
                "Nested source read unavailable",
                "Call memory and task reads directly so their temporary results retain authorization and version checks.",
                "nested_source_read",
            )
            return
        if (
            self.ctx.available_tools is not None
            and call.tool_id not in self.ctx.available_tools
        ):
            call.direct_result = _blocked(
                "Nested tool unavailable",
                f"Tool '{call.tool_id}' is not available to the current agent.",
                "nested_tool_unavailable",
            )
            return

        tool = self._tool(call)
        if tool is None:
            call.direct_result = _blocked(
                "Nested tool not found",
                f"Tool '{call.tool_id}' was not found.",
                "nested_tool_not_found",
            )
            return
        if tool.parallel_safe is False and not getattr(tool, "batch_serial_safe", False):
            guidance = (
                " Use computer(action='batch', actions=[...]) for ordered desktop actions."
                if call.tool_id == "computer" else ""
            )
            call.direct_result = _blocked(
                "Unsafe parallel tool blocked",
                f"Tool '{call.tool_id}' is not safe for parallel execution.{guidance}",
                "nested_tool_not_parallel_safe",
            )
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
        )
        if call.hook_prepared.blocked_result is not None:
            call.direct_result = call.hook_prepared.blocked_result

    def _tool(self, call):
        if self.ctx._tool_execution_lookup is not None:
            return self.ctx._tool_execution_lookup.get(call.tool_id)
        from tool.framework.registry import get_tool
        return get_tool(call.tool_id)

    async def _dispatch(self, call: _NestedCall) -> _NestedCall:
        call.part.status = ToolStatus.RUNNING
        await self._save(call, is_new=False)
        call.hook_outcome = await self.hooks.dispatch_execute(call.hook_prepared)
        return call

    async def _timed_out(self, call, timeout):
        call.hook_outcome = await self.hooks.timeout_execute(call.hook_prepared, timeout)
        return call

    async def _aborted_before_dispatch(self, call):
        if not call.persisted:
            await self._claim_slot(call)
        if not call.committed:
            if call.hook_prepared is not None:
                await self.hooks.abandon_execute(call.hook_prepared)
                call.hook_prepared = None
            if call.part.status == ToolStatus.RUNNING:
                call.direct_result = _blocked("Earlier dispatch pending reconciliation",
                    "The earlier dispatch has no terminal receipt.", "nested_outcome_unknown")
                call.direct_result.metadata["outcome_unknown"] = True
                call.committed = True  # Leave the existing slot for fenced recovery.
                return call
            call.direct_result = _blocked("Tool call aborted before dispatch",
                                          "Tool call aborted before dispatch.", "aborted_before_dispatch")
        return call

    def _scheduled_call(self, call, commit):
        async def prepare():
            await self._prepare(call)
            if call.direct_result is not None:
                return ToolCallPreparation.ready(call)
            return ToolCallPreparation.dispatch(partial(self._dispatch, call))

        return ScheduledToolCall(
            prepare=prepare, commit=commit,
            parallel_safe=lambda: getattr(self._tool(call), "parallel_safe", False) is True,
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

        from agent.tools.result_metadata import persisted_tool_metadata

        failed = bool(result.metadata.get("error") or result.metadata.get("blocked"))
        call.part.status = ToolStatus.ERROR if failed else ToolStatus.COMPLETED
        call.part.output = result.output
        call.part.title = result.title
        call.part.error = result.output if failed else None
        call.part.metadata = persisted_tool_metadata(result.metadata)
        await self._save(call, is_new=False)
        call.committed = True
        return result

    async def _close_canceled(self, calls: Sequence[_NestedCall]) -> None:
        for call in calls:
            if call.hook_prepared is not None:
                await self.hooks.abandon_execute(call.hook_prepared)
            if call.committed:
                continue
            if not call.persisted:
                continue
            call.part.status = ToolStatus.ERROR
            call.part.title = "Nested tool canceled"
            call.part.error = "Nested tool execution was canceled before commit."
            call.part.metadata = {
                "blocked": True,
                "failure_code": "nested_tool_canceled",
            }
            try:
                await self._save(call, is_new=False)
            except Exception:
                # A stale generation cannot close its Part; run-scoped tail
                # repair owns that exact recovery transition.
                pass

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
            await self._close_canceled(calls)
            raise

    async def execute_batch(
        self,
        invocations: Sequence[tuple[str, dict[str, Any]]],
    ) -> list[ToolResult]:
        """Prepare in order, run safe bodies concurrently, commit in order."""
        from tool.framework.batch import image_batch_rejection, image_call_count
        rejected = image_batch_rejection(sum(image_call_count(tool_id, args, self.ctx._tool_execution_lookup)
                                              for tool_id, args in invocations))
        if rejected is not None:
            return [rejected for _ in invocations]
        calls = [self._new_call(index, tool_id, args) for index, (tool_id, args) in enumerate(invocations)]
        results = []
        failed = 0

        async def commit(call):
            nonlocal failed
            result = await self._commit(call)
            results.append(result)
            failed += bool(result.metadata.get("error") or result.metadata.get("blocked"))
            await self.ctx.update_output(
                f"Batch: {len(results) - failed} completed, {failed} failed, "
                f"{len(calls) - len(results)} remaining.\n{result.title}\n{result.output[-1000:]}"
            )

        try:
            await run_ordered_tool_calls([self._scheduled_call(call, commit) for call in calls], self.ctx.abort)
            return results
        except BaseException:
            await self._close_canceled(calls)
            raise
