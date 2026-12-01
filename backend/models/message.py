"""Message and Part Pydantic models matching frontend types/session.ts."""
from __future__ import annotations

import time
from enum import Enum
from typing import Annotated, Any, Literal, Union

from pydantic import AfterValidator, BaseModel, Field

from core.identifier import ascending
from core.markdown import valid_skill_name


def _selected_skills(names: list[str]) -> list[str]:
    if not all(valid_skill_name(name) for name in names):
        raise ValueError("Invalid Skill name")
    return list(dict.fromkeys(names))


# Names selected by a human composer. The server resolves their contents and permissions.
SelectedSkills = Annotated[
    list[str],
    Field(max_length=32),
    AfterValidator(_selected_skills),
]


class MessageRole(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"


class SessionStatus(str, Enum):
    IDLE = "idle"
    BUSY = "busy"
    RETRY = "retry"
    ERROR = "error"
    COMPACTING = "compacting"
    WAITING_INPUT = "waiting_input"
    QUEUED = "queued"


class ToolStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    ERROR = "error"
    WAITING_INPUT = "waiting_input"


# ─── Token Usage ───
class StepContextPosition(BaseModel):
    """Where a verified platform snapshot was placed in the preceding request."""

    index: int = Field(gt=0)
    digest: str


class InputTokenAnchor(BaseModel):
    """The exact request whose provider input count calibrated a local estimate."""

    prompt_digest: str
    message_count: int = Field(ge=0)
    estimated_tokens: int = Field(ge=0)
    estimator: str | None = None  # Older anchors lack the scale of their local estimate.


class TokenUsage(BaseModel):
    input: int = 0
    output: int = 0
    cache: int = 0
    cache_read: int | None = Field(default=None, exclude_if=lambda value: value is None)
    cache_write: int | None = Field(default=None, exclude_if=lambda value: value is None)
    total: int = 0
    limit: int = 0
    cost: float = 0.0
    credits: str | None = None  # Exact credit amount; billing ledger is authoritative.
    context: int = 0  # Current context window usage (last step's input tokens)
    # Private proof for future context sizing. Session totals and public replies expose counts only.
    input_anchor: InputTokenAnchor | None = Field(default=None, exclude=True)
    context_position: StepContextPosition | None = Field(default=None, exclude=True)
    context_progress: str | None = Field(default=None, exclude=True)  # Private evidence for resumed runs.


# ─── Part Types (matching frontend types/session.ts) ───
class TextPart(BaseModel):
    type: Literal["text"] = "text"
    id: str = Field(default_factory=lambda: ascending("part"))
    text: str = ""
    #: Presentation channel for assistant prose.  Tool-step narration is
    #: commentary; only the terminal answer is final.  Older rows omit this
    #: field and the frontend falls back to the parent message's finish reason.
    channel: Literal["commentary", "final"] | None = None
    #: The provider stopped this reply at its output limit. The reply is kept,
    #: its end marked in the text (agent.model_adapter.TRUNCATED_REPLY_NOTE),
    #: but it is not a complete answer. Written only when true, so every other
    #: part's JSON is unchanged.
    truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    session_id: str = ""
    message_id: str = ""
    synthetic: bool = False
    ignored: bool = False
    # The server records authorship separately from the compatibility user role.
    # Missing provenance in old transcripts must never become human evidence.
    origin: Literal["human", "assistant_delegation", "task_result", "system_recovery", "unknown"] = "unknown"
    origin_ref: dict = Field(default_factory=dict)


class ReasoningPart(BaseModel):
    type: Literal["reasoning"] = "reasoning"
    id: str = Field(default_factory=lambda: ascending("part"))
    text: str = ""
    session_id: str = ""
    message_id: str = ""


class ToolTime(BaseModel):
    start: float = 0
    end: float = 0
    compacted: float | None = None


class ToolStateCompleted(BaseModel):
    status: Literal["completed"] = "completed"
    input: dict[str, Any] = {}
    output: str = ""
    title: str = ""
    metadata: dict[str, Any] = {}
    time: ToolTime = ToolTime()


class ToolStatePending(BaseModel):
    status: Literal["pending"] = "pending"
    input: dict[str, Any] = {}


class ToolStateRunning(BaseModel):
    status: Literal["running"] = "running"
    input: dict[str, Any] = {}
    time: ToolTime = ToolTime()


class ToolStateError(BaseModel):
    status: Literal["error"] = "error"
    input: dict[str, Any] = {}
    error: str = ""
    time: ToolTime = ToolTime()


ToolState = Union[ToolStateCompleted, ToolStatePending, ToolStateRunning, ToolStateError]


class ToolPartData(BaseModel):
    type: Literal["tool"] = "tool"
    id: str = Field(default_factory=lambda: ascending("part"))
    tool: str = ""
    status: ToolStatus = ToolStatus.PENDING
    input: dict[str, Any] | None = None
    output: str | None = None
    error: str | None = None
    title: str | None = None
    call_id: str = ""  # LLM's original tool_call_id (e.g. "call_xxx" for OpenAI, "functions.name:0" for Kimi)
    # API-hidden replay identity. ``tool`` remains the existing display field;
    # authorization and provider switching must never trust it as a canonical
    # ID.  Field-level exclusion protects both REST snapshots and SSE dumps.
    canonical_tool_id: str | None = Field(default=None, exclude=True, repr=False)
    wire_tool_name: str | None = Field(default=None, exclude=True, repr=False)
    provider_binding_digest: str | None = Field(default=None, exclude=True, repr=False)
    provider_dialect: str | None = Field(default=None, exclude=True, repr=False)
    stream_seq: int | None = Field(default=None, exclude=True, repr=False)
    duration: float | None = None
    # Tool-reported extras the UI renders (exit_code, blocked, …). Kept small:
    # the agent loop uses metadata for control flow too, so only public keys ship.
    metadata: dict[str, Any] | None = None
    session_id: str = ""
    message_id: str = ""
    state: ToolState | None = None


class StepStartPart(BaseModel):
    type: Literal["step-start"] = "step-start"
    id: str = Field(default_factory=lambda: ascending("part"))
    step: int = 0
    session_id: str = ""
    message_id: str = ""
    snapshot: str | None = None


class StepFinishPart(BaseModel):
    type: Literal["step-finish"] = "step-finish"
    id: str = Field(default_factory=lambda: ascending("part"))
    step: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    credits: str | None = None
    duration: float = 0.0
    session_id: str = ""
    message_id: str = ""
    snapshot: str | None = None


class CompactionPart(BaseModel):
    type: Literal["compaction"] = "compaction"
    id: str = Field(default_factory=lambda: ascending("part"))
    summary: str | None = None
    auto: bool = False
    stage_summary: bool = False
    # First message kept verbatim after this compaction. None means the summary
    # replaces everything before the boundary (pre-tail behaviour).
    tail_start_id: str | None = None
    # New compactions cite the immutable Agent-event snapshot they replaced.
    # All fields are optional as a group so transcripts written before the
    # event-range protocol remain readable.  Readers that see any one of them
    # validate the complete group before treating the summary as a boundary.
    source_event_start: int | None = None
    source_event_end: int | None = None
    source_event_digest: str | None = None
    covered_message_ids: list[str] | None = None
    replacement_id: str | None = None
    session_id: str = ""
    message_id: str = ""


class SubtaskPart(BaseModel):
    type: Literal["subtask"] = "subtask"
    id: str = Field(default_factory=lambda: ascending("part"))
    agent: str = ""
    description: str = ""
    status: ToolStatus = ToolStatus.PENDING
    output: str | None = None
    session_id: str = ""
    message_id: str = ""


class PatchFile(BaseModel):
    path: str
    additions: int = 0
    deletions: int = 0
    status: Literal["added", "modified", "deleted"] = "modified"


class PatchPart(BaseModel):
    type: Literal["patch"] = "patch"
    id: str = Field(default_factory=lambda: ascending("part"))
    files: list[PatchFile] = []
    path_encoding: Literal["literal"] = "literal"
    # Snapshot range this patch describes, so the UI can fetch exactly this
    # step's line-level diff instead of the session's cumulative one.
    from_snapshot: str | None = None
    to_snapshot: str | None = None
    session_id: str = ""
    message_id: str = ""


class FileRelation(BaseModel):
    """Why a file exists and which operation/business object owns it.

    File parts used to carry only bytes and a filename.  That forced clients
    to collect every image/video into one turn-wide gallery, losing the link
    between a segment, its script, and its output.  This optional envelope is
    deliberately generic: renderers may specialise on ``kind`` while unknown
    kinds still retain source, order, caption, and role.
    """

    source_part_id: str | None = None
    group_id: str | None = None
    role: Literal["input", "evidence", "intermediate", "result", "final"] = "result"
    kind: str = "file"
    label: str | None = None
    caption: str | None = None
    ordinal: int | None = None
    revision: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class FilePart(BaseModel):
    type: Literal["file"] = "file"
    id: str = Field(default_factory=lambda: ascending("part"))
    path: str = ""
    mime_type: str | None = None
    url: str | None = None
    #: file_assets id when this file travelled through OSS — the UI trades it
    #: for a fresh preview URL (presigned GETs expire).
    asset_id: str | None = None
    #: Exactly where the bytes live in the bucket. Stored rather than derived:
    #: the object name does not always match the path's basename (a screenshot
    #: at /tmp/obx-screen.png is stored as screen-<part>.png), and guessing it
    #: silently 404s — which used to drop the image and leave the model
    #: describing a screen it never saw.
    oss_key: str | None = None
    #: Bytes, when known; lets the card show a size without a round-trip.
    size: int | None = None
    #: A frame the agent produced only to look at (a computer-use screenshot).
    #: These arrive once per action, so context keeps only the newest few —
    #: unlike a user's attachment, which stays for the whole conversation.
    transient: bool = False
    #: Semantic ownership used by the chat's ordered artifact renderers.  It
    #: lives inside the JSON part, so adding it needs no relational migration.
    relation: FileRelation | None = None
    session_id: str = ""
    message_id: str = ""


class AgentSwitchPart(BaseModel):
    type: Literal["agent"] = "agent"
    id: str = Field(default_factory=lambda: ascending("part"))
    agent: str = ""
    session_id: str = ""
    message_id: str = ""


class RetryPart(BaseModel):
    type: Literal["retry"] = "retry"
    id: str = Field(default_factory=lambda: ascending("part"))
    attempt: int = 0
    reason: str | None = None
    session_id: str = ""
    message_id: str = ""


class PlanPart(BaseModel):
    type: Literal["plan"] = "plan"
    id: str = Field(default_factory=lambda: ascending("part"))
    path: str = ""
    status: Literal["writing", "ready", "accepted", "rejected"] = "writing"
    content: str = ""
    review_via_question: bool = False
    session_id: str = ""
    message_id: str = ""


# ─── Todo Types ───
TodoStatus = Literal["pending", "in_progress", "completed", "cancelled"]


class TodoItem(BaseModel):
    id: str = Field(default_factory=lambda: ascending("todo"))
    subject: str = ""
    description: str | None = None
    status: TodoStatus = "pending"
    #: Present-tense wording for the task being worked on ("Computing the
    #: year-on-year split"), which the UI uses as the card's heading.
    active_form: str | None = None
    priority: Literal["high", "medium", "low"] = "medium"
    #: Who put this item on the list. The model replaces the whole list on
    #: every write, so an item the *user* added has to be recognised and kept
    #: — see session.todo.replace_todos.
    source: Literal["model", "user"] = "model"
    #: When this item first became in_progress, ISO-8601. The UI's progress
    #: bar is a function of elapsed time, so this has to survive a reload —
    #: nothing else in the part stream records when a task started.
    started_at: str | None = None


class TodoList(BaseModel):
    items: list[TodoItem] = []


class TodoPart(BaseModel):
    """One snapshot of the todo list, at the point it changed.

    Appended (never updated in place) on every change, so the part stream
    carries the full history: which task was running when a tool ran, and
    what the list looked like at each step. The card is rebuilt from these
    alone — the todo *store* keeps only the latest list and cannot answer
    "what was in progress when this command ran".
    """
    type: Literal["todo"] = "todo"
    id: str = Field(default_factory=lambda: ascending("part"))
    items: list[TodoItem] = []
    #: What caused this snapshot: the model's todo_write, or a user edit.
    source: Literal["model", "user"] = "model"
    session_id: str = ""
    message_id: str = ""


class NextStepSuggestion(BaseModel):
    label: str = Field(min_length=1, max_length=32)
    prompt: str = Field(min_length=1, max_length=800)
    mode: Literal["send", "draft"]


class SuggestionsPart(BaseModel):
    """Auxiliary UI data, never replayed as instructions to the chat model."""
    type: Literal["suggestions"] = "suggestions"
    id: str = Field(default_factory=lambda: ascending("part"))
    # Missing status in historical parts means a completed result. A deadline
    # lets clients retire a pending placeholder after a worker restart.
    status: Literal["pending", "completed", "unavailable"] = "completed"
    expires_at: str | None = None
    items: list[NextStepSuggestion] = Field(default_factory=list, max_length=3)
    context_summary: str = Field(default="", max_length=800)
    model: str = ""
    session_id: str = ""
    message_id: str = ""


class SkillJobPart(BaseModel):
    """Historical receipt for a finished background skill job.

    The retired runtime wrote these zero-token parts into transcripts. Keep the
    wire model so old conversations remain readable without a live jobs API.
    """
    type: Literal["skill_job"] = "skill_job"
    id: str = Field(default_factory=lambda: ascending("part"))
    jobId: str = ""
    skillKey: str = ""
    operation: str = ""
    status: str = ""
    errorCode: str | None = None
    summary: str = ""
    #: Output files the job produced: {assetId, name, mime}. Embedded rather
    #: than fetched, so the transcript can show the result forever.
    artifacts: list[dict] = Field(default_factory=list)
    session_id: str = ""
    message_id: str = ""


# Union of all part types
MessagePart = Union[
    TextPart,
    ReasoningPart,
    ToolPartData,
    StepStartPart,
    StepFinishPart,
    CompactionPart,
    SubtaskPart,
    PatchPart,
    FilePart,
    AgentSwitchPart,
    RetryPart,
    PlanPart,
    TodoPart,
    SkillJobPart,
    SuggestionsPart,
]


# ─── Message Info (stored in storage) ───
class MessageInfo(BaseModel):
    """Internal message metadata stored to disk."""
    id: str
    session_id: str = Field(alias="sessionID", default="")
    role: MessageRole
    # User-specific fields
    agent: str | None = None
    model: str | None = None
    # {"type": "json_schema", "schema": {...}} on a user message; a bare
    # schema dict is also accepted. str is tolerated for older rows.
    format: dict | str | None = None
    system: str | None = None
    variant: str | None = None
    # Assistant-specific fields
    parent_id: str | None = Field(None, alias="parentID")
    model_id: str | None = None
    provider_id: str | None = None
    tokens: TokenUsage | None = None
    cost: float | None = None
    finish: str | None = None
    summary: bool | None = None
    structured: dict | None = None   # captured StructuredOutput payload
    error: dict[str, Any] | None = None

    class Config:
        populate_by_name = True


# ─── Message With Parts (returned to frontend) ───
class MessageWithParts(BaseModel):
    """Message with all its parts, returned to the frontend API."""
    id: str
    session_id: str
    role: MessageRole
    parts: list[MessagePart] = []
    created_at: str = ""
    client_message_id: str | None = None
    agent: str | None = None
    model: str | None = None
    variant: str | None = None
    # Fields needed for compaction boundary detection
    parent_id: str | None = None
    finish: str | None = None
    summary: bool | None = None
    tokens: TokenUsage | None = None
    error: dict | None = None
    reaction: str | None = None  # "up" | "down" — user feedback on an answer
    reaction_reason: str | None = None  # why a "down" was given (assistant/style.py REACTION_REASONS)
    # Structured output: the schema the user asked for, and what came back.
    format: dict | str | None = None
    structured: dict | None = None

    class Config:
        populate_by_name = True


# ─── Diff Types ───
class DiffLine(BaseModel):
    type: Literal["add", "del", "context"]
    content: str
    old_line: int | None = None
    new_line: int | None = None


class DiffHunk(BaseModel):
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[DiffLine] = []


class DiffEntry(BaseModel):
    path: str
    additions: int = 0
    deletions: int = 0
    status: Literal["added", "modified", "deleted"] = "modified"
    hunks: list[DiffHunk] = []


# ─── Conversion Functions ───
def to_api_message(info: MessageInfo, parts: list[MessagePart]) -> MessageWithParts:
    """Convert internal message + parts to API response format."""
    return MessageWithParts(
        id=info.id,
        session_id=info.session_id,
        role=info.role,
        parts=parts,
        created_at=id_to_iso(info.id),
        agent=info.agent,
        model=info.model,
        parent_id=info.parent_id,
        finish=info.finish,
        summary=info.summary,
    )


def id_to_iso(id_str: str) -> str:
    """Extract ISO timestamp from a ULID-based ID like 'message_01JXYZ...'."""
    from datetime import datetime, timezone
    try:
        from ulid import ULID
        # Strip prefix (e.g. "message_", "part_")
        ulid_part = id_str.split("_", 1)[1] if "_" in id_str else id_str
        ulid_obj = ULID.from_str(ulid_part)
        dt = datetime.fromtimestamp(ulid_obj.timestamp, tz=timezone.utc)
        return dt.isoformat()
    except Exception:
        return id_str


def to_api_part(part: MessagePart) -> dict[str, Any]:
    """Convert a part to frontend-compatible dict."""
    data = part.model_dump(exclude={"session_id", "message_id", "state"})

    # For tool parts, flatten the state into the top-level
    if isinstance(part, ToolPartData) and part.state:
        if hasattr(part.state, "output"):
            data["output"] = part.state.output
        if hasattr(part.state, "error"):
            data["error"] = part.state.error
        if hasattr(part.state, "title"):
            data["title"] = part.state.title
        if hasattr(part.state, "time"):
            data["duration"] = part.state.time.end - part.state.time.start if part.state.time.end else None
        data["status"] = part.state.status
        data["input"] = part.state.input

    return data
