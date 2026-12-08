"""A person's /name Skill selection, recorded as completed ``skill`` calls.

The ``skill`` tool declares ``input_calls`` (tool/framework/tool.py): the step
that first sees a human text part selecting Skills records one ``skill`` call
per name before the model's request (agent/processor.py
``record_input_calls``). Its result is the one the loader gives for that name,
from the same render function with the same metadata (``skill_sha256``), so
the selection is ordinary tool history: the turn's later requests and later
turns read it, the loader's size limit and supersede rule apply to it, and
compaction summarises it.

The selection is checked as an input reference: the person's permission to
open the Skill, not the model's. A name they may not open now is
recorded closed, and the conversation's earlier copies of that Skill are
cleared, so a failed re-selection never leaves an older body in force
(``agent.context.compaction.clear_tool_copies``). A name whose use needs
approval records that; the model's own ``skill`` call then asks for it and,
once approved, may open a Skill the model could not open alone
(``approval_source``).
"""
from __future__ import annotations

import hashlib

from core.log import create_logger
from core.markdown import canonical_skill_name, skill_call_name
from models.message import TextPart
from skill.provider import ScopeKey, skill_registry_for
from skill.skill_tool import (SkillArgs, _part_value, invocation_snapshot, load_selected_skill, prepare_skill_content,
                              render_skill)
from tool.framework.tool import ToolResult

log = create_logger("skill.selection")

#: ``skill_selection`` of a recorded selection that is not a body.
APPROVAL = "approval"
CLOSED = "closed"


def selected_names(part, user_id: str) -> tuple[str, ...]:
    """The Skills a person's own text part selects, once each; () for any other part."""
    if not (isinstance(part, TextPart) and part.origin == "human" and not part.synthetic and not part.ignored):
        return ()
    if part.origin_ref.get("actor_user_id") != user_id:
        return ()
    names = part.origin_ref.get("selected_skills")
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        return ()
    # Named as the loader names it (SkillArgs), so the call and its copies share one key.
    return tuple(dict.fromkeys(canonical_skill_name(name) for name in names if 0 < len(name) <= 500))


def source_digest(selected) -> str:
    """The catalogue entry a selection names, without its stable id (which can be a host path)."""
    return hashlib.sha256(f"{selected.provider_id}\0{selected.candidate.stable_id}".encode()).hexdigest()


async def selection_calls(part, ctx) -> list[tuple[dict, ToolResult]]:
    """``ToolInfo.input_calls`` of the ``skill`` tool: one ``(arguments, result)`` per selected name."""
    names = selected_names(part, ctx.user_id)
    if not names:
        return []
    registry = skill_registry_for(ctx.sandbox)
    try:
        snapshot = await invocation_snapshot(
            registry, ScopeKey(user_id=ctx.user_id, project_id=ctx.project_id, workdir=ctx.workdir))
    except Exception as exc:
        log.warning("Selected Skill catalogue unavailable error_type=%s", type(exc).__name__)
        snapshot = None
    return [({"name": name}, await _selection(name, ctx, registry, snapshot)) for name in names]


async def _selection(name: str, ctx, registry, snapshot) -> ToolResult:
    if ctx._authorize_tool is None:
        return await _closed(name, ctx)
    refusal = await ctx._authorize_tool("skill", {"name": name}, ctx=ctx, check_only=True, input_reference=True)
    if refusal is not None:
        selected = snapshot.selection(name) if snapshot is not None and snapshot.available else None
        if refusal.metadata.get("approval_required") and selected is not None and selected.candidate.user_invocable:
            return _approval(name, ctx, selected)
        return await _closed(name, ctx)
    if snapshot is None:
        return await _closed(name, ctx)
    skill = await load_selected_skill(name, ctx, registry, snapshot, surface="user")
    if isinstance(skill, ToolResult):
        return await _closed(name, ctx)
    args = SkillArgs(name=name)
    try:
        # Always the full body, never the unchanged pointer: a person's
        # selection is the newest copy, which supersedes any earlier one.
        return await render_skill(skill, args, ctx, snapshot=snapshot, prepared=prepare_skill_content(skill, args))
    except (OSError, ValueError) as exc:
        log.warning("Selected Skill instructions unavailable error_type=%s", type(exc).__name__)
        return await _closed(name, ctx)


def _approval(name: str, ctx, selected) -> ToolResult:
    if "skill" in (ctx.available_tools or ()):
        output = (f"The user selected the {name} skill. Use the skill tool to request approval for it "
                  f"(name \"{name}\"), then follow it.")
    else:
        output = f"The user selected the {name} skill. Selected skills that require approval cannot be opened in this mode."
    return ToolResult(title=f"Skill approval required: {name}", output=output,
                      metadata={"skill_selection": APPROVAL, "skill_source": source_digest(selected)})


async def _closed(name: str, ctx) -> ToolResult:
    """The person cannot open ``name`` now: say so, and clear the conversation's earlier copies of it."""
    from agent.context.compaction import clear_tool_copies

    if ctx.session_id and ctx.user_id:
        await clear_tool_copies(ctx.session_id, user_id=ctx.user_id, run_fence=ctx.run_fence, tool="skill", key=name)
    return ToolResult(
        title=f"Skill unavailable: {name}",
        output=(f"The user selected the {name} skill, but it is unavailable under the current access or version. "
                "Do not follow an earlier copy of it from this conversation. Ask the user to reselect it."),
        metadata={"skill_selection": CLOSED},
    )


def approval_source(view, name: str) -> str | None:
    """The entry a person's selection of ``name`` awaits approval for, or None.

    Read from the step's history (``ToolContext._history_view``), back to the
    newest input that is not synthetic: the selection hands off only within
    the turn that made it, and only while it is the newest completed
    ``skill`` result naming ``name`` (a body loaded after it ends the
    hand-off).
    """
    for message in reversed(view or ()):
        role = getattr(message, "role", None)
        # A projection may hand parts on as dicts (memory's does).
        if role == "user" and any(value.get("type") == "text" and not value.get("synthetic")
                                  for value in map(_part_value, getattr(message, "parts", ()))):
            return None
        if role != "assistant":
            continue
        for part in reversed(getattr(message, "parts", ())):
            value = _part_value(part)
            status = getattr(value.get("status"), "value", value.get("status"))
            if value.get("type") != "tool" or value.get("tool") != "skill" or status != "completed":
                continue
            if skill_call_name(value.get("input") if isinstance(value.get("input"), dict) else {}) != name:
                continue
            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            source = metadata.get("skill_source")
            return source if metadata.get("skill_selection") == APPROVAL and isinstance(source, str) else None
    return None
