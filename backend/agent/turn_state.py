"""Where a turn stands: the messages the loop's decisions hinge on, and when it ends.

Pure functions over the canonical message surface, free of I/O: the
backwards scan for the last user / assistant / finished messages, whether a
message still has tool calls awaiting results, the run's termination rule,
and which agent runs the next step. Moved out of ``agent/loop.py``
unchanged; the loop re-exports these names (4bb0d546:docs/kernel-refactor/core-split.md).
"""
from dataclasses import dataclass

from core.log import create_logger

# The moved code keeps the logger it had in agent/loop.py.
log = create_logger("agent.loop")


# Written onto a tool part by the post-loop cleanup when a tool call is
# abandoned after an abort or an exhausted retry. Such a part is not pending
# work: it must not keep the loop alive, and it must not be treated as a tool
# call the model is still waiting on.
ABORTED_TOOL_ERROR = "Tool execution aborted"


def _part_as_dict(part) -> dict:
    """Parts reach us as either plain dicts or pydantic models depending on the
    path they took through the store. Normalise before inspecting."""
    if isinstance(part, dict):
        return part
    if hasattr(part, "model_dump"):
        return part.model_dump()
    return {}


def is_orphaned_interrupted_tool(part) -> bool:
    """A tool part the cleanup gave up on, rather than one still in flight."""
    p = _part_as_dict(part)
    status = p.get("status")
    status = getattr(status, "value", status)
    if status != "error":
        return False
    if p.get("error") == ABORTED_TOOL_ERROR:
        return True
    from agent.recovery import is_recovered_tool_part

    return is_recovered_tool_part(p)


def has_live_tool_calls(message) -> bool:
    """Whether an assistant message carries tool calls still awaiting results.

    Some providers report finish="stop" on a message that nonetheless contains
    tool calls. Terminating there strands them: the results are never fed back
    and the run stops mid-task with no error. Mirrors opencode's hasToolCalls
    guard in session/prompt.ts.
    """
    if message is None:
        return False
    for part in (getattr(message, "parts", None) or []):
        p = _part_as_dict(part)
        if p.get("type") != "tool":
            continue
        if p.get("provider_executed") or p.get("providerExecuted"):
            continue  # the provider ran it; no result of ours is outstanding
        if is_orphaned_interrupted_tool(p):
            continue
        return True
    return False


def should_terminate(last_assistant, last_user) -> bool:
    """Pure termination decision for the outer loop.

    Kept free of I/O so the rule can be tested directly — it is the single
    condition that decides whether a run ends, and it has failed silently
    before.
    """
    if last_assistant is None or last_user is None:
        return False
    # Recovery can append an older turn's terminal reply after a new User.
    # That reply must not swallow the new input merely because its id is newer.
    parent_id = getattr(last_assistant, "parent_id", None)
    if parent_id and parent_id != last_user.id:
        return False
    if not getattr(last_assistant, "finish", None):
        return False
    # "unknown" is deliberately absent: opencode dropped it once the tool-call
    # check below made it redundant, and keeping it here would swallow genuine
    # terminations from providers that report an unrecognised finish reason.
    if last_assistant.finish in ("tool_calls", "tool-calls"):
        return False
    if has_live_tool_calls(last_assistant):
        return False
    return last_user.id < last_assistant.id


@dataclass
class MessageScan:
    """The three messages the loop's decisions hinge on."""

    last_user: object | None = None
    last_assistant: object | None = None
    last_finished: object | None = None   # newest assistant carrying a finish reason


def scan_messages(msgs: list) -> MessageScan:
    """Walk history backwards for the messages that drive the next decision.

    Stops as soon as both anchors are found rather than reading the whole
    transcript — history grows without bound and this runs every step.
    Mirrors opencode's scan in session/prompt.ts.
    """
    scan = MessageScan()
    for msg in reversed(msgs):
        role = msg.role if isinstance(msg.role, str) else msg.role.value
        if not scan.last_user and role == "user":
            scan.last_user = msg
        if role == "assistant":
            if not scan.last_assistant:
                scan.last_assistant = msg
            if not scan.last_finished and msg.finish:
                scan.last_finished = msg
        if scan.last_user and scan.last_finished:
            break
    return scan


#: Entrypoints of the synthetic notes an automatic compaction appends after its
#: summary (or after a skipped stage summary) to continue the interrupted turn.
COMPACTION_RESUME_ORIGIN = "compaction_continuation"
STAGE_RESUME_ORIGIN = "stage_summary_continuation"


def _field(part, name: str):
    return part.get(name) if isinstance(part, dict) else getattr(part, name, None)


def is_compaction_control(message) -> bool:
    """A compaction's request marker, or the note that continues the turn after it."""
    if getattr(message, "agent", None) == "compaction":
        return True
    return any(
        _field(part, "synthetic") and _field(part, "origin") == "system_recovery"
        and (_field(part, "origin_ref") or {}).get("entrypoint") in {COMPACTION_RESUME_ORIGIN, STAGE_RESUME_ORIGIN}
        for part in getattr(message, "parts", None) or ()
    )


def turn_input(msgs: list, previous=None):
    """The input the turn answers: the newest user message that is not compaction control.

    Every turn-level fact (tools, output format, locale, a product's action,
    the recall key) is read from it; the newest user message itself stays the
    anchor of termination and parent links. A compaction can fold the input
    into its summary, so the run passes the input it resolved before; a steer
    claimed later replaces it as any newer input does. A later run of that
    turn has none to pass: the loop then looks the input up by the turn
    (``agent.loop._folded_turn_input``).
    """
    for msg in reversed(msgs):
        role = msg.role if isinstance(msg.role, str) else msg.role.value
        if role == "user" and not is_compaction_control(msg):
            return msg
    return previous


def resolve_agent_name(last_user, session, is_child: bool = False) -> str:
    """Which agent runs this step.

    The user message wins over the session because tools that hand control
    over — plan_exit, for one — do it by synthesising a user message naming
    the agent to switch to.

    A subagent named on a top-level session is ignored rather than obeyed.
    `explore` and `general` are built to be handed one self-contained prompt
    by the task tool; run as the conversation's own agent they have no
    conversational prompt and, for explore, no way to edit anything. An older
    client that still lists them — they used to be offered — would otherwise
    strand the session in an agent that cannot hold a conversation.
    """
    from agent.agent import is_subagent
    from agent.extensions import session_kind

    # A kind bound to one agent (the personal assistant's) always runs it.
    bound = session_kind(getattr(session, "kind", "normal")).bound_agent
    if bound is not None:
        return bound

    name = (getattr(last_user, "agent", None)
            or getattr(session, "agent", None)
            or "build")
    if not is_child and is_subagent(name):
        log.warning(f"Ignoring subagent '{name}' named on a top-level session; using build")
        return "build"
    return name
