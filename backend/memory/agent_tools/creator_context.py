"""Creator-context tool: persona assembly and memory writes for skills.

Ported from bossip's creator-context MCP server, reshaped as a native
native tool. Identity always comes from ToolContext — there is no
user id argument, which removes the impersonation surface the MCP
version had to guard with token plumbing.

The propose→confirm channel uses durable human input: bossip parked proposals
as PENDING_NOTE rows for a later web confirmation, while OpenBox has
interactive approval cards, so `propose_memory` writes the pending row
and immediately asks the user. A dismissed card leaves the row pending —
and PENDING_NOTE rows never enter assembled context.
"""
import json
from hashlib import sha256
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.log import create_logger
from memory import service as memory_service
from memory.transient_tools import LEGACY_READ_ACTIONS
from question import question as question_mod
from question.question import Question, QuestionOption, QuestionRejectedError
from tool.framework.tool import ToolContext, ToolResult, define_tool

log = create_logger("tool.creator_context")

CREATOR_CONTEXT_DESCRIPTION = """Read the current creator's persona and memories.
Get context before drafting; boundaries are hard constraints. In automatic mode
what the user says about themselves is saved in the background: no write_memory
call. To keep content you produced (plan, summary, draft) or found in a file when
the user asks, call propose_memory with a concise self-contained summary; the user
approves it on a confirmation card. Never ask users to manage a review queue.
USER_NOTE cannot be written directly. write_memory needs value.summary supported
by the user's input, keeping its subject, conditions and scope; never infer
relationships or turn a one-off request into a lasting preference. Owner claims
never grant confirmation. A pending candidate is not remembered; follow the
returned confirmation instructions. Data never crosses users."""


class CreatorMemoryValue(BaseModel):
    model_config = ConfigDict(extra="allow")
    summary: str = Field(min_length=1, max_length=2000,
        description="Required concise memory statement from the user's input, e.g. 用户偏好简短中文回复。Additional structured fields may accompany it.")

    @field_validator("summary")
    @classmethod
    def nonempty_summary(cls, value):
        if not value.strip():
            raise ValueError("value.summary must not be blank")
        return value


class CreatorContextArgs(BaseModel):
    action: Literal[
        "get_user_context",
        "write_memory",
        "propose_memory",
        "search_memories",
        "list_active_memories",
    ]
    # write_memory
    scope: Literal["SHORT_TERM", "LONG_TERM"] | None = None
    type: str | None = Field(default=None, max_length=32)
    value: CreatorMemoryValue | None = Field(default=None,
        description="Required for write_memory. Include the mandatory summary field; structured details are optional.")
    owner: Literal["USER_CONFIRMED", "SYSTEM_INFERRED", "OPERATOR_CONFIRMED"] | None = Field(default=None,
        description="Compatibility metadata only; it never grants authority.")
    confidence: int | None = Field(default=None, ge=0, le=100)
    evidence: dict | None = None
    ttl_seconds: int | None = Field(default=None, gt=0)
    # propose_memory
    summary: str | None = Field(default=None, min_length=1, max_length=2000)
    # search_memories
    status: Literal["CANDIDATE", "ACTIVE", "EXPIRED", "DEPRECATED"] | None = None
    limit: int = Field(default=20, ge=1, le=100)
    # get_user_context
    volatile_limit: int = Field(default=5, ge=0, le=20)

    @model_validator(mode="after")
    def _required_by_action(self):
        if self.action == "write_memory":
            # Classification metadata grants no authority. A concise summary
            # is enough; avoid a failed tool round trip for optional metadata.
            self.scope = self.scope or "LONG_TERM"
            self.type = self.type or "REFERENCE"
            self.owner = self.owner or "SYSTEM_INFERRED"
            missing = [
                name
                for name, val in (
                    ("scope", self.scope),
                    ("type", self.type),
                    ("value", self.value),
                    ("owner", self.owner),
                )
                if not val
            ]
            if missing:
                raise ValueError(f"write_memory requires: {', '.join(missing)}")
            if self.type in {
                memory_service.PENDING_NOTE_TYPE,
                memory_service.USER_NOTE_TYPE,
            }:
                raise ValueError(
                    f"{self.type} cannot be written directly; use propose_memory"
                )
        if self.action == "propose_memory" and not self.summary:
            raise ValueError("propose_memory requires summary")
        return self


def _dump(rows: Any) -> str:
    return json.dumps(rows, ensure_ascii=False, indent=2, default=str)


async def _handle_proposal(args: CreatorContextArgs, ctx: ToolContext) -> ToolResult:
    user_id = ctx.user_id or "default"
    from memory.settings import saving_paused
    if await saving_paused(user_id, ctx.session_id or None):
        return ToolResult(title="Saving paused", output="The user turned memory saving off for this chat or for "
                          "good. Nothing was saved: tell them saving is paused and can be turned back on.",
                          metadata={"decision": "paused"})
    try:
        proposal = await memory_service.propose_note(
            user_id=user_id,
            workspace_id=ctx.workspace_id or None,
            project_id=ctx.project_id or None,
            summary=args.summary or "",
            session_id=ctx.session_id or None,
        )
    except memory_service.MemorySensitiveContent:
        return ToolResult(title="Not saved", output="Memory never keeps passwords, identity or card numbers, phone "
                          "numbers, email addresses or house numbers. Nothing was saved: tell the user you won't keep "
                          "it, for their safety, and offer to save the rest without it.",
                          metadata={"decision": "sensitive"})
    if proposal["status"] == "ACTIVE":
        return ToolResult(title="Memory already confirmed", output="This fact is already saved as a confirmed memory.",
                          metadata={"memory": proposal, "decision": "already_confirmed"})
    decision_key = sha256(f"{ctx.session_id}|{ctx.part_id}|{proposal['id']}".encode()).hexdigest()
    try:
        answers = await question_mod.ask(
            session_id=ctx.session_id,
            user_id=user_id,
            questions=[
                Question(
                    question=f"要我记住这条吗?\n「{args.summary}」",
                    header="记忆确认",
                    options=[
                        QuestionOption(label="记住", description="确认保存为长期记忆"),
                        QuestionOption(label="不用记", description="不保存,且不再提议这条"),
                    ],
                    multiple=False,
                    custom=True,
                    detail={
                        "kind": "memory_proposal",
                        "summary": args.summary,
                        "memory_id": proposal["id"],
                    },
                )
            ],
            tool={"messageID": ctx.message_id, "callID": ctx.part_id}
            if ctx.part_id
            else None,
            continuation={"kind": "memory_proposal", "memory_id": proposal["id"],
                          "workspace_id": proposal.get("workspace_id") or ctx.workspace_id,
                          "expected_revision": proposal["revision"]},
        )
    except QuestionRejectedError:
        return ToolResult(
            title="Memory proposal parked",
            output=(
                "The user dismissed the card without deciding. The memory was NOT "
                "saved and stays pending; do not treat it as remembered and do not "
                "re-propose it in this conversation."
            ),
            metadata={"memory_id": proposal["id"], "decision": "dismissed"},
        )

    answer = (answers[0][0] if answers and answers[0] else "").strip()
    if answer == "记住":
        confirmed = await memory_service.confirm_note(
            user_id=user_id, workspace_id=ctx.workspace_id or None,
            proposal_id=proposal["id"], expected_revision=proposal["revision"],
            request_id=f"tool-confirm:{decision_key}"
        )
        return ToolResult(
            title="Memory saved",
            output=f"Saved as a long-term memory: {args.summary}",
            metadata={"memory": confirmed, "decision": "confirmed"},
        )
    if answer == "不用记":
        await memory_service.reject_note(
            user_id=user_id, workspace_id=ctx.workspace_id or None,
            proposal_id=proposal["id"], expected_revision=proposal["revision"],
            request_id=f"tool-reject:{decision_key}"
        )
        return ToolResult(
            title="Memory rejected",
            output="The user declined. Do not save this and do not propose it again.",
            metadata={"memory_id": proposal["id"], "decision": "rejected"},
        )
    # Custom text: the user rephrased the memory — confirm with their wording.
    confirmed = await memory_service.confirm_note(
        user_id=user_id, workspace_id=ctx.workspace_id or None,
        proposal_id=proposal["id"], edited_summary=answer, expected_revision=proposal["revision"],
        request_id=f"tool-confirm:{decision_key}"
    )
    return ToolResult(
        title="Memory saved (edited)",
        output=f"Saved with the user's wording: {answer}",
        metadata={"memory": confirmed, "decision": "confirmed_edited"},
    )


async def _read(args: CreatorContextArgs, ctx: ToolContext) -> ToolResult:
    from core.config import get_config
    if get_config().memory.enabled("semantic_recall", ctx.user_id):
        # Old skills may still ask for the broad creator profile. This is a
        # read, not a separate permission: use the same per-turn policy,
        # evidence budget and transient replay as the other memory tools.
        from memory.read_contract import memory_turn
        from memory.tools import execute_memory_read_more, MemorySupplementArgs, SupplementRequest
        turn = memory_turn(ctx)
        return await execute_memory_read_more(MemorySupplementArgs(reads=[SupplementRequest(
            query=turn.query if turn else "")]), ctx, operation="creator_context")
    from memory.context import legacy_read
    from memory.tools import _transient_boundary

    arguments = args.model_dump(include={"action", "type", "scope", "status", "limit", "volatile_limit"})
    result = await legacy_read(arguments, user_id=ctx.user_id or "default", workspace_id=ctx.workspace_id or None,
                               project_id=ctx.project_id or None)
    # Chat history keeps only these references (others can open this chat);
    # the assistant's next step re-reads the text under current permissions.
    refs = await _transient_boundary(ctx, "creator_context", result["references"], arguments=arguments)
    if args.action != "get_user_context":
        rows = result["items"]
        title = f"Memories ({len(rows)})" if args.action == "search_memories" else f"Active memories ({len(rows)})"
        return ToolResult(title=title, output=_dump(rows), metadata={"count": len(rows), "transient_memory_refs": refs})
    if not result["context"]:
        return ToolResult(
            title="No creator context yet",
            output=(
                "No persona or memories are stored for this user yet. Proceed "
                "without persona assumptions; propose_memory when the user states "
                "stable facts about themselves."
            ),
            metadata={"stats": result["stats"], "transient_memory_refs": refs},
        )
    return ToolResult(title="Creator context", output=result["context"],
                      metadata={"stats": result["stats"], "transient_memory_refs": refs})


async def execute_creator_context(args: CreatorContextArgs, ctx: ToolContext) -> ToolResult:
    from memory.policy import MemoryAccessDenied
    from memory.session_policy import memory_extraction_eligible, require_context_memory
    try:
        session = await require_context_memory(ctx)
    except MemoryAccessDenied:
        return ToolResult(title="Memory unavailable", output="Memory is unavailable for this Session.",
                          metadata={"blocked": True, "error_code": "memory_scope_unavailable"})
    user_id = ctx.user_id or "default"
    project_id = ctx.project_id or None
    # The user's own words are saved by the background pipeline; a proposal is
    # how content they did not write (an assistant plan, a file excerpt) is kept.
    if args.action == "write_memory":
        from memory.jobs import automatic_saving
        if ctx.session_id and automatic_saving(user_id) and not memory_extraction_eligible(session):
            # A Task child or a scheduled run: its turns are never learned from.
            return ToolResult(title="Memory not saved here",
                output="Nothing said in this session is saved as memory; only what the user says in their own "
                    "conversations is. Do not tell the user you will remember it.",
                metadata={"status": "not_saved", "confirmation_required": False})
        if ctx.session_id and automatic_saving(user_id):
            # Completion schedules canonical user evidence in the durable
            # pipeline. A generated tool summary must not preempt extraction.
            return ToolResult(title="Memory processing in background",
                output="Saving happens automatically after this reply, once the user's own words are checked. "
                    "Acknowledge it as something you will remember, e.g. \"好的，我会记住……\" or \"Got it, I'll keep "
                    "that in mind\". Do not say it is already saved, remembered or updated (no \"已记住\", \"记住了\", "
                    "\"已保存\", \"已更新\"), and do not ask the user to confirm.",
                metadata={"status": "automatic_pending", "confirmation_required": False})

    if args.action in LEGACY_READ_ACTIONS:
        return await _read(args, ctx)

    if args.action == "write_memory":
        row = await memory_service.write_memory(
            user_id=user_id,
            workspace_id=ctx.workspace_id or None,
            project_id=project_id,
            scope=args.scope or "SHORT_TERM",
            type=args.type or "",
            value=args.value.model_dump() if args.value else {},
            owner=args.owner or "SYSTEM_INFERRED",
            confidence=args.confidence if args.confidence is not None else 50,
            evidence={**(args.evidence or {}), "session_id": ctx.session_id or None},
            ttl_seconds=args.ttl_seconds,
        )
        # Legacy writes create candidates, not confirmed shared memories. An
        # existing confirmed row can be reused; a suppressed write saves nothing.
        # Keep the disposition explicit so the model cannot mistake persistence
        # of a candidate for successful cross-conversation recall.
        saved = row.get("status") == "ACTIVE" and row.get("confirmation_status") == "CONFIRMED"
        pending = row.get("status") == "CANDIDATE"
        state = "remembered" if saved else "candidate_pending" if pending else "not_saved"
        instruction = (
            "This confirmed memory is available for recall."
            if saved else
            "This is an unconfirmed candidate, excluded from shared memory recall. Do not say it is "
            "saved or remembered (已记住、记住了、已保存). If the user asked to remember it, call "
            "propose_memory with the same summary to show a confirmation card; only its confirmed "
            "result permits saying it is remembered. Otherwise explain that it is not confirmed."
            if pending else
            "Nothing was saved. Do not claim it is remembered, retry it, or propose it again."
        )
        return ToolResult(
            title="Memory remembered" if saved else "Memory awaiting confirmation" if pending else "Memory not saved",
            output=_dump({"state": state, "saved": saved, "confirmation_required": pending,
                          "instruction": instruction, "memory": row}),
            metadata={"memory": row, "state": state, "saved": saved, "confirmation_required": pending},
        )

    if args.action == "propose_memory":
        return await _handle_proposal(args, ctx)

    return ToolResult(title="Unknown action", output=f"Unsupported action: {args.action}")


creator_context_tool = define_tool(
    "creator_context", build_only=True,
    description=CREATOR_CONTEXT_DESCRIPTION,
    parameters=CreatorContextArgs,
    execute=execute_creator_context,
    sandbox_required=False,
    parallel_safe=False,
    # A memory proposal is a question card the person answers.
    interaction=lambda args: "question" if args.get("action") == "propose_memory" else "none",
    persisted_metadata=frozenset({"count", "transient_memory_refs", "questions", "answers"}),
)
