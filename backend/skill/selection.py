"""Project a human's selected workflows into this turn's model requests."""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from html import escape
from weakref import WeakKeyDictionary

from agent.extensions import TurnInputRefused, plugin_state, set_plugin_state
from core.log import create_logger
from models.message import TextPart
from skill.provider import ScopeKey, SkillDefinition, skill_registry_for
from skill.skill_tool import SkillArgs, SkillContent, load_selected_skill, prepare_skill_content, render_skill, visible_copy_digest, workspace_snapshot
from tool.framework.tool import ToolResult

log = create_logger("skill.selection")


def _input_batch(message):
    return next((part.origin_ref.get("input_batch_id") for part in getattr(message, "parts", ())
                 if isinstance(part, TextPart) and part.origin_ref.get("inbox_id")), None)


def _selected(part):
    return (isinstance(part, TextPart) and part.origin == "human" and not part.synthetic
            and not part.ignored and part.origin_ref.get("selected_skills"))


def _compaction_resume(user):
    return user is not None and any(
        isinstance(part, TextPart) and part.synthetic and part.origin == "system_recovery"
        and part.origin_ref.get("entrypoint") in {"compaction_continuation", "stage_summary_continuation"}
        for part in user.parts)


def _needs_turn_inputs(messages, latest):
    if _compaction_resume(latest):
        return True
    if latest is None or not any(isinstance(part, TextPart) and (part.synthetic or part.origin_ref.get("inbox_id"))
                                 for part in latest.parts):
        return False
    # A steer or system continuation may follow a selection in this turn. The
    # fenced Driver, not the user-role message sequence, identifies the turn.
    return any(message.role == "user" and message is not latest
               and (_compaction_resume(message) or any(_selected(part) for part in message.parts))
               for message in messages)


def _selected_parts(messages):
    """The latest user input may contain several messages claimed at the same Inbox boundary."""
    tail = next((i for i in reversed(range(len(messages))) if getattr(messages[i], "role", None) == "user"), None)
    if tail is None:
        return []
    start = tail
    batch = _input_batch(messages[tail])
    if batch and batch == messages[tail].id:
        while start and getattr(messages[start - 1], "role", None) == "user" and _input_batch(messages[start - 1]) == batch:
            start -= 1
    return [
        (message, part)
        for message in messages[start:tail + 1] for part in message.parts
        if _selected(part)
    ]


async def _pin(ctx, part, pins):
    """Merge first-use identities under the Session / run fence, without writing Skill bodies."""
    from db.base import get_db_session
    from db.models.part import Part
    from session.agent_event_log import AgentEventPrefixDriftError, prepare_agent_event_write
    from session.session import record_projection_in_tx, update_part_data_locked

    fence = (ctx.session_id, ctx.run_id, ctx.run_generation)
    async with get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id, run_fence=fence)
        row = await db.get(Part, part.id)
        if (row is None or row.user_id != ctx.user_id or row.session_id != ctx.session_id
                or row.message_id != part.message_id or row.type != "text"):
            raise AgentEventPrefixDriftError("Selected Skill input is no longer present")
        data = row.data
        ref = data.get("origin_ref") or {}
        if (data.get("origin") != "human" or data.get("synthetic") or data.get("ignored")
                or ref.get("actor_user_id") != ctx.user_id
                or ref.get("selected_skills") != part.origin_ref.get("selected_skills")):
            raise AgentEventPrefixDriftError("Selected Skill input changed before it could be pinned")
        previous = ref.get("selected_skill_versions", {})
        if not isinstance(previous, dict):
            raise AgentEventPrefixDriftError("Invalid persisted Skill version metadata")
        observed = part.origin_ref.get("selected_skill_versions", {})
        if any(name in previous and previous[name] != identity and
               (name not in observed or previous[name] != observed[name]) for name, identity in pins.items()):
            raise AgentEventPrefixDriftError("The request already selected a different Skill version")
        merged = {**previous, **pins}
        if merged != previous:
            data, message_id = await update_part_data_locked(db, owner, part.id,
                {**data, "origin_ref": {**ref, "selected_skill_versions": merged}},
                user_id=ctx.user_id, run_fence=fence)
            await record_projection_in_tx(db, ctx.session_id, ctx.user_id, "part.committed",
                {"part": data, "operation": "updated"}, message_id=message_id, part_id=part.id)


def _version_digest(fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class _SelectedCopy:
    identity: str
    source: tuple[str, str]
    sandbox: object
    installation: str | None
    members: dict[str, str] | None
    skill: SkillDefinition
    instructions: SkillContent

    async def render(self, ctx, snapshot, cache):
        key = (self.skill.name, self.identity)
        if key not in cache:
            cache[key] = await render_skill(self.skill, SkillArgs(name=self.skill.name), ctx,
                                            snapshot=snapshot, prepared=self.instructions)
        return cache[key]


# ToolContexts change each step. Their abort event belongs to one live run;
# releasing the run also releases its already-authorized instruction bytes.
_turn_copies = WeakKeyDictionary()


def _copies(ctx, part):
    if not ctx.run_fence:
        return {}
    scope = (ctx.run_fence, ctx.user_id, ctx.workspace_id, ctx.project_id, ctx.workdir, part.id)
    return _turn_copies.setdefault(ctx.abort, {}).setdefault(scope, {})


def _old_listing_matches(copy, selected, skill, instructions, args):
    candidate = selected.candidate
    members = skill.metadata.get("package_members")
    if copy.source[0] != selected.provider_id:
        return False
    if copy.installation:
        # The desktop installation identity includes a package-wide digest.
        # Compare the original manifest before accepting its newly added files.
        if (copy.installation != candidate.metadata.get("install_dir")
                or not copy.members or not isinstance(members, dict)
                or len(members) <= len(copy.members) or any(members.get(path) != digest for path, digest in copy.members.items())):
            return False
    elif copy.source[1] != candidate.stable_id or not set(copy.instructions.files) < set(instructions.files):
        return False
    try:
        frozen = prepare_skill_content(skill, args, scoped=True, pinned_files=copy.instructions.files)
    except (OSError, ValueError):
        return False
    return _pin_identity(copy.source, candidate, frozen) == copy.identity


def _pin_identity(source, candidate, instructions):
    return "v2:" + _version_digest([*source, candidate.source, candidate.scope.user_id,
                                    candidate.scope.project_id, candidate.scope.workdir, instructions.digest])


async def _load_pinned(ctx, part, names, registry, snapshot):
    """Revalidate the selected source and preserve the exact authorized instructions."""
    cached_bodies = plugin_state(ctx, "skill.selection_bodies", {})
    bodies = {}
    new_pins = {}
    pinned = part.origin_ref.get("selected_skill_versions", {})
    if not isinstance(pinned, dict):
        return {}
    copies = _copies(ctx, part)
    verified = {}
    for name in names:
        previous = pinned.get(name)
        copy = copies.get(name)
        if copy is not None and (copy.identity != previous or copy.sandbox is not ctx.sandbox):
            copy = None
        selected = snapshot.selection(name) if snapshot is not None else None
        if selected is None:
            if (copy is not None and snapshot is not None and any(
                d.provider_id == copy.source[0] and d.code in {"sandbox_catalogue_unavailable", "sandbox_catalogue_stale"}
                for d in snapshot.diagnostics
            )):
                bodies[name] = await copy.render(ctx, snapshot, cached_bodies)
            else:
                copies.pop(name, None)
            continue
        # Some remote providers version their directory metadata separately from body edits.
        # Revalidate the selected source before each freeze even when rendering was cached.
        skill = await load_selected_skill(name, ctx, registry, snapshot, surface="user")
        if isinstance(skill, ToolResult):
            if (copy is not None and copy.source == (selected.provider_id, selected.candidate.stable_id)
                    and skill.metadata.get("temporarily_unavailable")):
                bodies[name] = await copy.render(ctx, snapshot, cached_bodies)
            else:
                copies.pop(name, None)
            continue
        # Stable IDs can be absolute filesystem paths. Store only a digest in the public Part.
        source = (selected.provider_id, selected.candidate.stable_id)
        args = SkillArgs(name=name)
        try:
            instructions = prepare_skill_content(skill, args, scoped=True)
        except (OSError, ValueError) as exc:
            log.warning("Selected Skill instructions unavailable error_type=%s", type(exc).__name__)
            copies.pop(name, None)
            continue
        candidate = selected.candidate
        identity = _pin_identity(source, candidate, instructions)
        if copy is not None and previous != identity:
            if _old_listing_matches(copy, selected, skill, instructions, args):
                bodies[name] = await copy.render(ctx, snapshot, cached_bodies)
                continue
            copies.pop(name, None)
        if name in pinned and previous != identity:
            # A historical pin can migrate only while its old full proof still matches.
            # Its old proof covered only SKILL.md, not the bundle listing, included
            # references or remote resource base. Those require a new selection.
            if instructions.files or skill.base_dir or previous != _version_digest(
                    [*source, selected.provider_revision, skill.content]):
                continue
        selected_copy = _SelectedCopy(identity, source, ctx.sandbox, candidate.metadata.get("install_dir"),
                                      skill.metadata.get("package_members"), replace(skill, metadata={}), instructions)
        bodies[name] = await selected_copy.render(ctx, snapshot, cached_bodies)
        verified[name] = selected_copy
        if previous != identity:
            new_pins[name] = identity
    if new_pins:
        await _pin(ctx, part, new_pins)
        part.origin_ref["selected_skill_versions"] = {**pinned, **new_pins}
    copies.update(verified)
    set_plugin_state(ctx, "skill.selection_bodies", cached_bodies)
    return bodies


async def _explicit_snapshot(ctx):
    registry = skill_registry_for(ctx.sandbox)
    scope = ScopeKey(user_id=ctx.user_id, project_id=ctx.project_id, workdir=ctx.workdir)
    try:
        return registry, await workspace_snapshot(registry, scope, ctx.workspace_id)
    except Exception as exc:
        log.warning("Selected Skill catalogue unavailable error_type=%s", type(exc).__name__)
        return registry, None


async def _instructions(ctx, part, loaded, messages):
    names = part.origin_ref["selected_skills"]
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        return ""
    names = tuple(dict.fromkeys(names))
    allowed = []
    approvals = []
    already_approved = set()
    if ctx._authorize_tool is not None:
        for name in names:
            refusal = await ctx._authorize_tool("skill", {"name": name}, ctx=ctx, check_only=True, input_reference=True)
            if refusal is not None:
                _copies(ctx, part).pop(name, None)
                if not refusal.metadata.get("approval_required"):
                    continue
            if visible_copy_digest(messages, name, after_input=part.message_id or ""):
                already_approved.add(name)
            elif refusal is None:
                allowed.append(name)
            else:
                approvals.append(name)

    bodies = {}
    if allowed or approvals:
        registry, snapshot = await _explicit_snapshot(ctx)
        if allowed:
            bodies = await _load_pinned(ctx, part, allowed, registry, snapshot)
        if snapshot is not None and snapshot.available:
            pending = {}
            for name in approvals:
                selected = snapshot.selection(name)
                if selected is not None and selected.candidate.user_invocable:
                    pending[name] = (selected, part)
            approvals = list(pending)
            if pending:
                previous = plugin_state(ctx, "skill.selection_approvals", {})
                set_plugin_state(ctx, "skill.selection_approvals", {**previous, **pending})
        else:
            approvals = []
    fragments = []
    for name, result in bodies.items():
        if name not in loaded:
            loaded[name] = result
            fragments.append(result.output)
    if fragments:
        fragments.insert(0, "The user selected the following workflows. Follow the supplied instructions "
                            "without loading these skills again.")
    if approvals:
        prompt = ("Use the skill tool to request approval for the selected workflow(s): "
                  if "skill" in (ctx.available_tools or ()) else
                  "The selected workflows require approval and cannot be opened in this mode: ")
        fragments.append(prompt + ", ".join(escape(name) for name in approvals))
    missing = [name for name in names if name not in bodies and name not in approvals and name not in already_approved]
    if missing:
        fragments.append("Selected workflows unavailable under the current access or version: "
                         + ", ".join(escape(name) for name in missing) + ". Ask the user to reselect them.")
    return "\n\n".join(fragments)


async def _check_body_budget(ctx, bodies):
    """An over-budget selection will be injected again after every history summary."""
    if not ctx.model_id:
        return
    from agent.model.capabilities import get_model_context_limit
    from agent.model.llm import request_output_tokens
    from agent.model.tool_payload import proxy_token_count
    from core.config import get_config

    config = get_config().compaction
    window = get_model_context_limit(ctx.model_id)
    output = request_output_tokens(ctx.model_id, getattr(ctx.chat_step, "variant", None))
    limit = config.input_threshold(window, output) if config.auto else max(1, window - output)
    # Six bytes per character bounds UTF-8 and JSON escapes in the serialized text.
    # Most selections fit even this loose bound and never need another tokenization.
    if 6 * sum(len(body.output) + 2 for body in bodies.values()) < limit:
        return

    # The callback can project the same authorized bytes more than once while
    # freezing a request. Only reuse the count for those exact rendered strings.
    texts = tuple(body.output for body in bodies.values())
    previous = plugin_state(ctx, "skill.selection_measurement")
    if previous is not None and previous[0] == texts:
        tokens = previous[1]
    else:
        def count():
            content = "\n\n".join(texts)
            return proxy_token_count(json.dumps(content, ensure_ascii=False)[1:-1])

        tokens = await asyncio.to_thread(count)
        set_plugin_state(ctx, "skill.selection_measurement", (texts, tokens))
    if tokens >= limit:
        raise TurnInputRefused("SELECTED_SKILLS_TOO_LARGE",
            f"所选 Skill 正文合计约 {tokens} tokens，已达到当前模型的输入预算 {limit} tokens。"
            f"请拆分或缩短以下 Skill 后重新发送：{', '.join(bodies)}。")


class SelectedSkillProjection:
    name = "skill.selected"

    def needs_refresh(self, messages):
        latest = next((m for m in reversed(messages) if getattr(m, "role", None) == "user"), None)
        return _needs_turn_inputs(messages, latest) or bool(_selected_parts(messages))

    def request_needs_refresh(self, ctx):
        return plugin_state(ctx, "skill.selection_present", False)

    async def project(self, messages, *, ctx=None, session_id=None, user_id=None, for_compaction=False):
        if ctx is None:
            return messages
        if plugin_state(ctx, "skill.selection_approvals"):
            set_plugin_state(ctx, "skill.selection_approvals", {})
        if for_compaction:
            set_plugin_state(ctx, "skill.selection_present", False)
            return messages
        if plugin_state(ctx, "skill.selected"):
            set_plugin_state(ctx, "skill.selected", {})
        loaded = {}
        additions = {}
        latest = next((m for m in reversed(messages) if getattr(m, "role", None) == "user"), None)
        if (_needs_turn_inputs(messages, latest) and latest.session_id == ctx.session_id
                and ctx.run_id and ctx.run_generation):
            from agent.inbox import current_run_input_texts
            inputs = await current_run_input_texts(ctx.session_id, ctx.user_id, ctx.run_id, ctx.run_generation)
            selected = [(latest, part) for part in inputs if _selected(part)]
        else:
            selected = _selected_parts(messages)
        selected = [(user, part) for user, part in selected
                    if part.origin_ref.get("actor_user_id") == ctx.user_id and user.session_id == ctx.session_id]
        # A continuation can recover selected input from its fenced turn. The
        # continuation marker alone carries no evidence to recheck at dispatch.
        set_plugin_state(ctx, "skill.selection_present", bool(selected))
        for user, part in selected:
            text = await _instructions(ctx, part, loaded, messages)
            if text:
                additions.setdefault(user.id, []).append(TextPart(text=text))
        if loaded:
            await _check_body_budget(ctx, loaded)
            set_plugin_state(ctx, "skill.selected", {name: body.metadata["skill_sha256"] for name, body in loaded.items()})
        if not additions:
            return messages
        # Detached parts keep the instructions out of persisted history and summaries.
        return [message.model_copy(update={"parts": [*message.parts, *additions[message.id]]})
                if message.id in additions else message for message in messages]
