"""Skill tool: load and inject skill content."""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator

from core.markdown import canonical_skill_name, skill_call_name

from core.log import create_logger
from skill import dev_browser
from skill.invocation import catalogue_policy
from tool.framework.permission_subjects import PermissionSubjects
from tool.framework.tool import Supersedes, ToolResult, ToolContext, ToolInfo, define_tool

log = create_logger("tool.skill")

if TYPE_CHECKING:
    from permission.permission import CataloguePermissions
    from skill.provider import SkillCatalogSnapshot, SkillDefinition, SkillRegistry


class SkillArgs(BaseModel):
    name: str = Field(min_length=1, max_length=500, validation_alias=AliasChoices("name", "skill"),
                      description="Exact name of the skill to load")
    args: str = Field(default="", description="Optional arguments for the skill")

    @field_validator("name")
    @classmethod
    def canonical_builtin_name(cls, name):
        return canonical_skill_name(name)

    @model_validator(mode="before")
    @classmethod
    def consistent_name(cls, value):
        if isinstance(value, dict) and "skill" in value and "name" in value and value["name"] != value["skill"]:
            raise ValueError("name and legacy skill must identify the same workflow")
        return value


class SkillSearchArgs(BaseModel):
    query: str = Field(
        default="",
        max_length=500,
        description="Short words describing the needed skill.",
    )
    name: str | None = Field(
        default=None,
        max_length=500,
        description="Optional exact skill name. Exact lookup does not fall back to fuzzy matching.",
    )


#: Where the container keeps user-installed skills, and the convenience symlink
#: inside the workspace that points at it. Built-in skills live elsewhere and
#: are not covered by that link.
USER_SKILLS_DIR = "/data/skills"
WORKSPACE_SKILLS_LINK = "/workspace/skills"
_SCOPED_SKILL_SEGMENT = re.compile(r"^u-[0-9a-f]{20}$")

_BASE_DESCRIPTION = """\
Load a specialized skill that provides domain-specific instructions and workflows.

When you recognize that a task matches one of the available skills, use this tool to load the full skill instructions. The skill will inject detailed instructions, workflows, and access to bundled resources into the conversation context.

Usage:
- Pass the exact skill name from the available directory as name
- Skills can accept optional arguments via the args parameter
- At the start of a new user request continuing a skill's workflow, reload that skill: an earlier turn's instructions may precede an application update. Reuse the loaded instructions within the current request.
- When a user references a "slash command" or "/<something>", it may map to a skill — use this tool to load it
- The skill content will be returned in the tool output for you to follow"""

COMPACT_SKILL_DESCRIPTION = (
    "Use a listed workflow when it matches, or search permitted workflows with skill_search before declaring "
    "a capability unavailable. Load it by exact name for the current request and reuse it within that request. "
    "A workflow supplied with the current user request is already loaded. Skills do not grant permissions."
)
#: The heading precedes the portable catalogue.
RESIDENT_CATALOGUE_LEAD = "Built-in skills (load one by exact name with the skill tool):"

#: One line per built-in Skill. The full frontmatter hint (up to 500
#: characters) stays in skill_search results; the resident line only has to
#: let the model recognise the workflow.
RESIDENT_DESCRIPTION_CHARS = 160
#: Count the catalogue with the other portable prompt material on every request.
RESIDENT_CATALOGUE_HARD_CHARS = 3_000
_RESIDENT_NOTICE = (
    "  <notice>Only built-in workflows are listed. Workflows installed on the cloud "
    "desktop are found with skill_search.</notice>"
)


def _host_bundle_note(name: str, skill: SkillDefinition) -> list[str]:
    """What the model can do with a host Skill's bundled files.

    A built-in's runtime files ship in the sandbox at its resource base; its
    reference guides were read by the host provider. Another host Skill's
    files are not reachable from the agent's tools.
    """
    if skill.references:
        return ["Use the following bundled reference guides when following this skill.", *skill.references]
    if skill.resource_base:
        return [f"The instructions above are the application's current built-in {name} skill.",
                f"Its bundled runtime files are deployed at {skill.resource_base}/ in the sandbox.",
                "Use the exact documented script/reference paths there. If one is missing, report the missing dependency; do not search other directories."]
    return ["This skill is installed on the backend host, not in",
            "your workspace. The files below ship with it but are",
            "NOT readable from here — follow the instructions above",
            "without trying to open them."]


def _skill_digest(block: str) -> str:
    """SHA-256 of the effective ``<skill_content>`` block the model receives.

    Covers the body after ``$ARGUMENTS`` substitution plus the base directory
    and file listing. Platform guidance appended after the block is not part of it.
    """
    return hashlib.sha256(block.encode("utf-8")).hexdigest()


def _part_value(part) -> dict:
    if isinstance(part, dict):
        return part
    if hasattr(part, "model_dump"):
        try:
            value = part.model_dump()
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def visible_copy_digest(view, name: str, *, after_input: str | None = None) -> str | None:
    """Digest of the newest ``name`` body the model can still read this step.

    The view is the exact projected history of this provider step, so a copy
    removed by a compaction replacement or the memory read policy is absent,
    and a pruned copy carries the compacted marker. Unchanged replies are
    skipped: they point at a body, they are not one. A result without a digest
    (older sessions) counts as changed.
    """
    if not view:
        return None
    if after_input is not None:
        # A same-turn steer does not invalidate an approved result already in
        # the model view. Compaction may have removed the original input.
        start = next((i for i, message in enumerate(view) if message.id == after_input), None)
        if start is None:
            start = next((i for i in reversed(range(len(view))) if view[i].role == "user"), len(view))
        view = view[start + 1:]
    for message in reversed(view):
        if getattr(message, "role", None) != "assistant":
            continue
        for part in reversed(getattr(message, "parts", ())):
            value = _part_value(part)
            if value.get("type") != "tool" or value.get("tool") != "skill":
                continue
            status = getattr(value.get("status"), "value", value.get("status"))
            if status != "completed":
                continue
            state = value.get("state") if isinstance(value.get("state"), dict) else {}
            arguments = value.get("input")
            if not isinstance(arguments, dict):
                arguments = state.get("input") if isinstance(state.get("input"), dict) else {}
            if skill_call_name(arguments) != name:
                continue
            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            if metadata.get("skill_unchanged"):
                continue
            time_info = state.get("time") if isinstance(state.get("time"), dict) else {}
            if time_info.get("compacted"):
                return None
            digest = metadata.get("skill_sha256")
            return digest if isinstance(digest, str) and digest else None
    return None


def _loaded_body(arguments: dict, metadata: dict) -> str | None:
    """The Skill whose body a completed load returned (``Supersedes.key``).

    A body copy carries its digest (``skill_sha256``). An unchanged-reload
    reply (``skill_unchanged``) only points at a body, and a failed load (stale
    catalogue, unreachable provider, unknown name) has no digest: neither may
    be the newest copy that lets an older real body go.
    """
    digest = metadata.get("skill_sha256")
    if metadata.get("skill_unchanged") or not isinstance(digest, str) or not digest:
        return None
    return skill_call_name(arguments)


def _reload_note(name: str) -> str:
    """What a kept body becomes in a summary's input (``Supersedes.note``)."""
    name = name[:120]
    return (f"[The {name} skill was loaded here. Its instructions are not kept in this "
            f"summary: note in the summary that the {name} skill was in use and must be "
            f"loaded again with the skill tool before continuing its workflow.]")


#: Pruning keeps the newest body per Skill; a summary says which Skills to load again.
SKILL_BODIES = Supersedes(key=_loaded_body, note=_reload_note)


def _skill_block_or_unchanged(
    name: str,
    output_parts: list[str],
    ctx: ToolContext,
    *,
    require_full_body: bool = False,
) -> tuple[list[str], dict]:
    """A5: keep the body, or replace it with a short pointer when unchanged.

    The digest is always reported. Only when the newest visible copy has the
    same digest does the reply drop the body. The title keeps its "Loaded
    skill" prefix, which the Light skill gate reads.
    """
    digest = _skill_digest("\n".join(output_parts))
    metadata: dict = {"skill_sha256": digest}
    from agent.extensions import plugin_state
    selected = plugin_state(ctx, "skill.selected", {})
    if not require_full_body and (
        selected.get(name) == digest or visible_copy_digest(ctx._history_view, name) == digest
    ):
        metadata["skill_unchanged"] = True
        escaped = html.escape(name, quote=True)
        output_parts = [
            f'<skill_unchanged name="{escaped}" sha256="{digest[:12]}">',
            f"The {escaped} skill is unchanged since it was last loaded in this conversation. "
            "Follow the instructions in that earlier skill result. If that result is no longer "
            "in the conversation (for example after a summary), load the skill again to "
            "receive the full text.",
            "</skill_unchanged>",
        ]
    return output_parts, metadata


async def _execute_skill(
    args: SkillArgs,
    ctx: ToolContext,
    *,
    registry: "SkillRegistry | None" = None,
    snapshot: "SkillCatalogSnapshot | None" = None,
) -> ToolResult:
    """Load through the exact provider snapshot the step advertised.

    Agent resolution always binds ``registry`` and ``snapshot``. The unbound
    module-level ``skill_tool`` is only the registry's AgentDef entry and
    fails closed instead of guessing a catalogue.
    """
    if registry is None or snapshot is None:
        return _unavailable(args.name)
    from agent.extensions import plugin_state

    # Only an authenticated selection awaiting this ordinary tool approval
    # can use the user surface. Model-supplied arguments never grant it.
    handoff = plugin_state(ctx, "skill.selection_approvals", {}).get(args.name)
    if handoff is not None and not args.args:
        requested, part = handoff
        if snapshot.selection(args.name) != requested:
            return _unavailable(args.name)
        from skill.selection import _load_pinned
        bodies = await _load_pinned(ctx, part, [args.name], registry, snapshot)
        return bodies.get(args.name) or _unavailable(args.name)
    selected = await load_selected_skill(args.name, ctx, registry, snapshot, surface="model")
    if isinstance(selected, ToolResult):
        return selected
    return await render_skill(selected, args, ctx, snapshot=snapshot)


def _loaded_title(name: str, digest_metadata: dict) -> str:
    if digest_metadata.get("skill_unchanged"):
        return f"Loaded skill: {name} (unchanged)"
    return f"Loaded skill: {name}"


def _unavailable(name: str) -> ToolResult:
    return ToolResult(title=f"Skill not found: {name}", output=f"No skill named '{name}' exists in the selected catalog.")


async def load_selected_skill(
    name: str,
    ctx: ToolContext,
    registry: "SkillRegistry",
    snapshot: "SkillCatalogSnapshot",
    *, surface: Literal["model", "user"],
) -> SkillDefinition | ToolResult:
    """Load only the provider/revision selected by the advertised catalog."""
    from skill.provider import (
        ScopeKey,
        SkillCatalogueUnavailable,
        SkillScopeMismatch,
        SkillSnapshotStale,
    )

    try:
        caller_scope = ScopeKey(
            user_id=ctx.user_id,
            project_id=ctx.project_id,
            workdir=ctx.workdir,
        )
        selected = snapshot.selection(name)
        flag = "user_invocable" if surface == "user" else "model_invocable"
        if selected is not None and not getattr(selected.candidate, flag):
            return _unavailable(name)
        skill = await registry.load(snapshot, name, scope=caller_scope)
    except SkillScopeMismatch:
        return ToolResult(
            title=f"Skill scope mismatch: {name}",
            output="The advertised skill belongs to another user or project scope.",
            metadata={"error": "skill_scope_mismatch"},
        )
    except SkillSnapshotStale:
        return ToolResult(
            title=f"Skill changed; refresh required: {name}",
            output=(
                "The Skill provider changed after this catalog was selected. "
                "Retry on the next Agent step so the Skill can be rediscovered safely."
            ),
            metadata={"error": "skill_snapshot_stale"},
        )
    except SkillCatalogueUnavailable:
        return ToolResult(
            title=f"Skill catalogue unavailable: {name}",
            output="No complete or last-known-good Skill catalogue is available.",
            metadata={"error": "skill_catalogue_unavailable"},
        )
    except Exception as exc:
        from httpx import TransportError
        log.debug(
            "Selected Skill load failed skill=%s error_type=%s",
            name,
            type(exc).__name__,
        )
        return ToolResult(
            title=f"Could not load skill: {name}",
            output=(
                "The selected Skill provider could not load the body. This is an "
                "infrastructure failure; retrying on the next step may work."
            ),
            metadata={"error": "skill_provider_unreachable",
                      "temporarily_unavailable": isinstance(exc, (ConnectionError, TimeoutError, TransportError))},
        )

    if skill is None or not getattr(skill, flag):
        return _unavailable(name)

    return skill


@dataclass
class SkillContent:
    text: str
    lines: list[str]
    files: list[str]
    source: str

    @property
    def digest(self):
        return _skill_digest("\n".join(self.lines))


def prepare_skill_content(skill: SkillDefinition, args: SkillArgs, *,
                          pinned_files: list[str] | None = None) -> SkillContent:
    """Format the exact stable instruction block from what the provider loaded.

    The provider has read everything shown: the body, the bundled file names
    and a built-in's inline reference guides (skill/providers/host.py).
    """
    content = skill.content
    base_dir = skill.base_dir
    host_only = skill.trust == "host"
    source = "backend_host" if host_only else "sandbox"
    if dev_browser.applies(args.name, base_dir) and (managed := dev_browser.current_body(content)) is not None:
        # Older factory images ship eager-start instructions.
        content, source = managed, "managed_browser_bundle"
    if args.args:
        content = content.replace("$ARGUMENTS", args.args)
    files = list(pinned_files) if pinned_files is not None else list(skill.files)

    output_parts = [
        f'<skill_content name="{html.escape(args.name, quote=True)}">',
        content.strip(),
    ]
    if base_dir:
        output_parts.extend([
            "",
            f"Base directory for this skill: {base_dir}",
            "Relative paths in this skill should be resolved from this directory.",
        ])
        relative_skill_path = base_dir.removeprefix(f"{USER_SKILLS_DIR}/")
        first_segment = relative_skill_path.split("/", 1)[0]
        if (
            base_dir.startswith(f"{USER_SKILLS_DIR}/")
            and not _SCOPED_SKILL_SEGMENT.fullmatch(first_segment)
        ):
            output_parts.append(
                f"The skill directory is also reachable at {WORKSPACE_SKILLS_LINK}/."
            )
        elif _SCOPED_SKILL_SEGMENT.fullmatch(first_segment):
            output_parts.append(
                "This is your tenant-scoped Skill directory; use the exact base "
                "directory above for bundled scripts and references."
            )
    if files:
        output_parts.append("")
        if host_only:
            output_parts.extend(_host_bundle_note(args.name, skill))
        output_parts.append("<skill_files>")
        output_parts.extend(f"  {filename}" for filename in files[:50])
        if len(files) > 50:
            output_parts.append(f"  ... and {len(files) - 50} more files")
        output_parts.append("</skill_files>")
    output_parts.append("</skill_content>")
    return SkillContent(content, output_parts, files, source)


async def render_skill(skill: SkillDefinition, args: SkillArgs, ctx: ToolContext, *,
                       snapshot: SkillCatalogSnapshot | None = None, prepared: SkillContent | None = None) -> ToolResult:
    block = prepared or prepare_skill_content(skill, args)
    output_parts, digest_metadata = _skill_block_or_unchanged(args.name, block.lines, ctx, require_full_body=prepared is not None)
    if dev_browser.applies(args.name, skill.base_dir):
        # A new list keeps the prepared content and its pin immutable.
        output_parts = [*output_parts, *dev_browser.platform_notes(
            block.text, unchanged=bool(digest_metadata.get("skill_unchanged")), ctx=ctx)]
    await _record_skill_loaded(args.name, block, output_parts, ctx)
    return ToolResult(
        title=_loaded_title(args.name, digest_metadata),
        output="\n".join(output_parts),
        metadata={**digest_metadata, **({"provider": skill.provider_id, "provider_revision": skill.provider_revision,
                                        "catalog_revision": snapshot.revision} if snapshot is not None else {})},
    )


async def _record_skill_loaded(name, block: SkillContent, output_parts, ctx):
    from agent.recording import context_of, current, record
    trace = context_of(ctx) or current()
    if trace:
        await record("skill.loaded", {"name": name, "content": block.text,
            "effective_content": "\n".join(output_parts),
            "sha256": hashlib.sha256(block.text.encode()).hexdigest(),
            "source": block.source, "files": block.files,
            "status": "completed"}, context=trace)


async def portable_skill_prompt(ruleset: CataloguePermissions, workspace_id: str | None, *, snapshot=None) -> str:
    catalogue = await resident_skill_catalogue(ruleset, snapshot=snapshot)
    return f"{RESIDENT_CATALOGUE_LEAD}\n{catalogue}" if catalogue else ""


def _skill_tool_for_catalogue(
    registry: "SkillRegistry | None" = None,
    snapshot: "SkillCatalogSnapshot | None" = None,
) -> ToolInfo:
    async def selected(args: SkillArgs, ctx: ToolContext) -> ToolResult:
        return await _execute_skill(
            args,
            ctx,
            registry=registry,
            snapshot=snapshot,
        )

    async def resident(ruleset, workspace_id):
        return await portable_skill_prompt(ruleset, workspace_id, snapshot=snapshot)

    return define_tool(
        "skill",
        description=_BASE_DESCRIPTION,
        parameters=SkillArgs,
        execute=selected,
        sandbox_required=False,
        never_prune=True,
        supersedes=SKILL_BODIES,
        resident_prompt=resident,
        # A rule names the Skill (skill/secret-* deny); "*" would never match it.
        permission_subjects=PermissionSubjects(targets=lambda args, workdir: [skill_call_name(args) or ""]),
        persisted_metadata=frozenset({"skill_sha256", "skill_unchanged"}),
        exposure="loader",
        listed=False,
    )


skill_tool = _skill_tool_for_catalogue()


# The listing rides along on every request of every step, so it is budgeted
# rather than unbounded. Measured on synthetic catalogues: at full description a
# 250-skill install rendered 16,454 tokens per request, and a single skill whose
# frontmatter description had run to 40k characters rendered 10,188 on its own.
#
# A frontmatter description is a one-line trigger hint by design — enough for the
# model to decide whether to load the skill, which is when the real content
# arrives. Anything past that is paid for on every request and read on none.
from core.markdown import MAX_DESCRIPTION_CHARS, clip_description as _clip

LISTING_BUDGET_TOKENS = 2_000
LISTING_HARD_CHARS_DEFAULT = 8_000
SKILL_SEARCH_MAX_RESULTS = 5
SKILL_SEARCH_RESULT_CHARS = 2_000
SKILL_SEARCH_INDEX_NAME_CHARS = 500

_SEARCH_WORDS = re.compile(r"[\w.-]+", re.UNICODE)
_HAN_PHRASE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,}")
_XML_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SEARCH_NOTICE = (
    "  <notice>More skills are available; use skill_search to find them.</notice>"
)


class SkillListingCompanionRequired(RuntimeError):
    """A complete Skill directory cannot fit without its search companion."""


def _xml_text(value, limit: int | None = None) -> str:
    """Return XML-safe text, optionally bounded without splitting entities."""
    raw = _XML_CONTROL.sub("", str(value or ""))
    if limit is None:
        return html.escape(raw, quote=True)
    if limit <= 0:
        return ""

    escaped: list[str] = []
    used = 0
    for character in raw:
        fragment = html.escape(character, quote=True)
        if used + len(fragment) > limit:
            suffix = "…"
            while escaped and used + len(suffix) > limit:
                used -= len(escaped.pop())
            return "".join(escaped) + suffix[: max(0, limit - used)]
        escaped.append(fragment)
        used += len(fragment)
    return "".join(escaped)


def _listing_hard_chars() -> int:
    try:
        from core.config import get_config

        return int(get_config().tool_exposure.skill_listing_hard_chars)
    except Exception:
        return LISTING_HARD_CHARS_DEFAULT


def _listing_entries(skills: list[dict]) -> list[tuple[str, str]]:
    entries = []
    for skill in skills:
        name = str(skill.get("name") or "")
        if name:
            entries.append((name, _clip(skill.get("description", ""))))
    return sorted(entries, key=lambda item: item[0])


def _full_listing_block(name: str, description: str) -> list[str]:
    return [
        "  <skill>",
        f"    <name>{_xml_text(name)}</name>",
        f"    <description>{_xml_text(description)}</description>",
        "  </skill>",
    ]


def _permitted(skills: list[dict], ruleset: CataloguePermissions) -> list[dict]:
    """Drop skills the agent is denied, so its catalogue matches its reach.

    Mirrors opencode's SkillV2.available(). Listing a skill the agent cannot
    load costs tokens on every request to advertise a guaranteed refusal.
    """
    skills = [skill for skill in skills if catalogue_policy(skill)["model_invocable"]]
    if not ruleset:
        return skills
    from permission.permission import PermissionPlanes
    planes = ruleset if isinstance(ruleset, PermissionPlanes) else PermissionPlanes(ruleset)
    try:
        return [skill for skill in skills if planes.decision("skill", skill.get("name", "")) in {"ask", "allow"}]
    except Exception as exc:
        log.warning("Skill catalogue permission unavailable error_type=%s", type(exc).__name__)
        return []


def render_listing(skills: list[dict], budget: int = LISTING_BUDGET_TOKENS) -> str:
    """Render the complete legacy listing used by the PR#0 meter.

    Names are kept for every skill even when descriptions have to go: the model
    can still load one by name. This function deliberately remains unbounded so
    measurement sees the complete would-be wire. PR#5 applies its hard cap only
    after this value has been measured and only when ``skill_search`` is present.
    """
    from core.token import token_estimate

    entries = _listing_entries(skills)
    lines = ["<available_skills>"]
    spent = 0
    names_only: list[str] = []

    for name, description in entries:
        if names_only:
            names_only.append(name)
            continue
        block = _full_listing_block(name, description)
        cost = token_estimate("\n".join(block))
        if spent + cost > budget:
            names_only.append(name)
            continue
        lines.extend(block)
        spent += cost

    if names_only:
        log.info(f"Skill listing over budget: {len(names_only)} of {len(entries)} "
                 f"listed by name only")
        lines.append("  <!-- Description budget reached. These skills are also")
        lines.append("       available; call the tool by name to see what one does. -->")
        for name in names_only:
            lines.append(f"  <skill><name>{_xml_text(name)}</name></skill>")

    lines.append("</available_skills>")
    rendered = "\n".join(lines)
    hard_chars = _listing_hard_chars()
    if len(rendered) > hard_chars:
        # PR#0 stays measurement-only. The caller performs the PR#5 bounded
        # materialization only after it has also built a searchable index.
        log.warning(
            "skill_listing over_hard_budget chars=%s hard=%s entries=%s; "
            "complete meter preserved",
            len(rendered),
            hard_chars,
            len(entries),
        )
    return rendered


def _render_bounded_listing(
    skills: list[dict],
    *,
    hard_chars: int,
    budget: int = LISTING_BUDGET_TOKENS,
) -> str:
    """Render a stable XML prefix plus a fixed search notice under the cap."""
    from agent.model.tool_payload import proxy_token_count

    entries = _listing_entries(skills)
    lines = ["<available_skills>"]
    spent = 0
    descriptions_exhausted = False
    closing = "</available_skills>"

    for name, description in entries:
        full = _full_listing_block(name, description)
        cost = proxy_token_count("\n".join(full))
        if descriptions_exhausted or spent + cost > budget:
            descriptions_exhausted = True
            block = [f"  <skill><name>{_xml_text(name)}</name></skill>"]
        else:
            block = full

        candidate = "\n".join([*lines, *block, _SEARCH_NOTICE, closing])
        if len(candidate) > hard_chars or proxy_token_count(candidate) > budget:
            break
        lines.extend(block)
        if not descriptions_exhausted:
            spent += cost

    rendered = "\n".join([*lines, _SEARCH_NOTICE, closing])
    # Config validation keeps this at >=500. Stay fail-closed if a test or
    # hand-built config violates that contract: never emit an oversized wire.
    if len(rendered) > hard_chars:
        rendered = "\n".join([
            "<available_skills>",
            "  <notice>Use skill_search to find available skills.</notice>",
            closing,
        ])
    if len(rendered) > hard_chars:
        raise ValueError("skill listing hard cap is too small for the search notice")
    return rendered


def _render_resident_catalogue(
    skills: list[dict],
    *,
    hard_chars: int,
    budget: int = LISTING_BUDGET_TOKENS,
) -> str:
    """One escaped line per built-in Skill, inside the listing budget.

    Same budget as the listing it replaces in portable mode: descriptions
    stop at ``budget`` tokens (names only after that) and the rendered block
    never exceeds ``hard_chars``. Sorted by name so the text is stable across
    steps and stays inside the provider's prefix cache.
    """
    from agent.model.tool_payload import proxy_token_count

    def text(value) -> str:
        # Element text, not an attribute: quotes need no escaping.
        return html.escape(_XML_CONTROL.sub("", str(value or "")), quote=False)

    head = "<available_skills>"
    closing = "</available_skills>"
    lines = [head]
    remaining = hard_chars - len("\n".join([head, _RESIDENT_NOTICE, closing]))
    descriptions_fit = True
    tokens_left = budget - proxy_token_count("\n".join([head, _RESIDENT_NOTICE, closing]))
    entries = [(f"  - {text(name)}", description) for name, description in _listing_entries(skills)]
    names_chars = sum(len(bare) + 1 for bare, _ in entries)
    for bare, description in entries:
        names_chars -= len(bare) + 1
        hint = _clip(description, RESIDENT_DESCRIPTION_CHARS)
        full = f"{bare}: {text(hint)}" if hint else bare
        cost = proxy_token_count("\n" + full)
        descriptions_fit = descriptions_fit and cost <= tokens_left and len(full) + 1 + names_chars <= remaining
        line = full if descriptions_fit else bare
        cost = cost if descriptions_fit else proxy_token_count("\n" + line)
        if len(line) + 1 > remaining or cost > tokens_left:
            break
        lines.append(line)
        remaining -= len(line) + 1
        tokens_left -= cost
    rendered = "\n".join([*lines, _RESIDENT_NOTICE, closing])
    # Account for names, delimiters and the notice in both budgets.
    while len(lines) > 1 and proxy_token_count(rendered) > budget:
        lines.pop()
        rendered = "\n".join([*lines, _RESIDENT_NOTICE, closing])
    return rendered if len(rendered) <= hard_chars and proxy_token_count(rendered) <= budget else ""


async def resident_skill_catalogue(ruleset: CataloguePermissions, *, snapshot=None) -> str:
    """The permission-filtered catalogue of the backend host's own Skills.

    Reads the step's snapshot rows whose trust is "host" (the checkout's
    built-ins and the operator's directories); a deferred step that has no
    snapshot yet reads the host-only registry. Skills installed in the sandbox
    stay out: their text is untrusted and listing them would mean a tunnel
    read on every step. Returns "" when nothing is permitted or the scan
    fails, so the caller can still advertise skill_search.
    """
    try:
        if snapshot is None:
            from skill.provider import ScopeKey, skill_registry_for

            snapshot = (await skill_registry_for(None).snapshot(ScopeKey())).for_invocation()
        host = [{"name": row.name, "description": row.description}
                for row in snapshot.skills if row.trust == "host" and row.model_invocable]
    except Exception as exc:
        log.debug("Built-in Skill catalogue unavailable error_type=%s", type(exc).__name__)
        return ""
    permitted = _permitted(host, ruleset or [])
    if not permitted:
        return ""
    return _render_resident_catalogue(
        permitted, hard_chars=min(_listing_hard_chars(), RESIDENT_CATALOGUE_HARD_CHARS))


def _skill_search_index(skills: list[dict]) -> tuple[tuple[str, str], ...]:
    """Detach only permitted names and short hints; never retain Skill bodies."""
    index: dict[str, str] = {}
    for skill in skills:
        name = str(skill.get("name") or "")
        # Valid installed names are short slugs. Refuse an adversarial host
        # frontmatter name that would otherwise make every lexical scan
        # unbounded; the tool schema enforces the same exact-name ceiling.
        if not name or len(name) > SKILL_SEARCH_INDEX_NAME_CHARS or name in index:
            continue
        index[name] = _clip(skill.get("description", ""))
    return tuple(sorted(index.items(), key=lambda item: item[0]))


def _han_pairs(text: str) -> set[str]:
    """Contiguous Han pairs match unsegmented queries against short directory hints."""
    return {phrase[i:i + 2] for phrase in _HAN_PHRASE.findall(text) for i in range(len(phrase) - 1)}


def _rank_skill_search(
    index: tuple[tuple[str, str], ...],
    args: SkillSearchArgs,
) -> list[tuple[str, str]]:
    if args.name is not None:
        name = canonical_skill_name(args.name)
        return [item for item in index if item[0] == name][:1]

    query = args.query.strip().casefold()
    terms = [word.casefold() for word in _SEARCH_WORDS.findall(query)[:16] if word]
    if not terms:
        return []

    pairs = _han_pairs(query)
    ranked: list[tuple[int, str, str]] = []
    for name, hint in index:
        folded_name = name.casefold()
        folded_hint = hint.casefold()
        score = 0
        if query == folded_name:
            score += 100
        elif folded_name.startswith(query):
            score += 40
        elif query in folded_name:
            score += 20
        for term in terms:
            if term == folded_name:
                score += 20
            elif folded_name.startswith(term):
                score += 8
            elif term in folded_name:
                score += 4
            elif term in folded_hint:
                score += 1
        if pairs:
            overlap = len(pairs.intersection(_han_pairs(folded_name + " " + folded_hint)))
            # A single pair from a long sentence is too weak to reveal a candidate.
            # A standalone two-character keyword already matches the lexical path.
            if overlap >= 2:
                score += min(overlap, 12)
        if score:
            ranked.append((score, name, hint))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [(name, hint) for _score, name, hint in ranked[:SKILL_SEARCH_MAX_RESULTS]]


def _render_skill_search_results(
    matches: list[tuple[str, str]],
    *,
    hard_chars: int = SKILL_SEARCH_RESULT_CHARS,
) -> tuple[str, int]:
    if not matches:
        message = "No permitted skills matched. Try an exact name or narrower keywords."
        return (
            message[:hard_chars],
            0,
        )

    closing = "</skill_search_results>"
    lines = ["<skill_search_results>"]
    rendered_count = 0
    for name, hint in matches:
        block = [
            "  <skill>",
            f"    <name>{_xml_text(name, 120)}</name>",
            f"    <hint>{_xml_text(hint, 140)}</hint>",
            "  </skill>",
        ]
        candidate = "\n".join([*lines, *block, closing])
        if len(candidate) > hard_chars:
            break
        lines.extend(block)
        rendered_count += 1
    rendered = "\n".join([*lines, closing])
    if len(rendered) > hard_chars:
        raise AssertionError("skill search renderer exceeded its hard cap")
    return rendered, rendered_count


async def _execute_skill_search(
    args: SkillSearchArgs,
    ctx: ToolContext,
    index: tuple[tuple[str, str], ...],
) -> ToolResult:
    max_calls = max(1, int(ctx.exposure.max_search_calls))
    max_reveals = max(1, int(ctx.exposure.max_reveals))
    max_result_chars = max(100, int(ctx.exposure.max_result_chars))
    if ctx.exposure.search_calls >= max_calls:
        return ToolResult(
            title="Skill search limit reached",
            output="This step already used the bounded capability-search limit.",
            metadata={"blocked": True},
        )
    ctx.exposure.search_calls += 1

    remaining_ids = max_reveals - len(ctx.exposure.revealed_ids)
    remaining_chars = max_result_chars - ctx.exposure.result_chars
    if remaining_ids <= 0 or remaining_chars <= 0:
        return ToolResult(
            title="Skill result limit reached",
            output="The bounded capability-result budget for this step is exhausted.",
            metadata={"blocked": True},
        )
    minimum_envelope_chars = len(
        "<skill_search_results>\n</skill_search_results>"
    )
    if remaining_chars < minimum_envelope_chars:
        return ToolResult(
            title="Skill result limit reached",
            output="The bounded capability-result budget for this step is exhausted.",
            metadata={"blocked": True},
        )

    matches = _rank_skill_search(index, args)
    unseen = [
        item
        for item in matches
        if f"skill:{item[0]}" not in ctx.exposure.revealed_ids
    ][:remaining_ids]
    output, rendered_count = _render_skill_search_results(
        unseen,
        hard_chars=min(SKILL_SEARCH_RESULT_CHARS, remaining_chars),
    )
    selected = unseen[:rendered_count]
    if matches and not selected:
        return ToolResult(
            title="Skill result budget exhausted",
            output="Matching skills exceeded the remaining bounded result budget.",
            metadata={"blocked": True},
        )
    ctx.exposure.revealed_ids.update(
        f"skill:{name}" for name, _hint in selected
    )
    ctx.exposure.result_chars += len(output)
    return ToolResult(
        title=f"Found {len(selected)} skills" if selected else "No matching skills",
        output=output,
        metadata={"count": len(selected)},
    )


def _skill_search_for(skills: list[dict]) -> ToolInfo:
    index = _skill_search_index(skills)

    async def search(args: SkillSearchArgs, ctx: ToolContext) -> ToolResult:
        return await _execute_skill_search(args, ctx, index)

    return define_tool(
        "skill_search",
        description=(
            "Search the permitted Skill directory by exact name or short keywords. "
            "Returns at most five names and short hints; use skill(name=...) next to "
            "load the selected instructions."
        ),
        parameters=SkillSearchArgs,
        execute=search,
        sandbox_required=False,
        parallel_safe=False,
        discovery_hint="Find a permitted Skill whose name is not in the bounded listing.",
        persisted_metadata=frozenset({"count"}),
        exposure="discovery",
        listed=False,
    )


# The lazy registry entry and the permitted index have the same provider schema.
skill_search_tool = _skill_search_for([])


async def invocation_snapshot(registry, scope):
    """Return the confirmed invocation directory shared by explicit selection, discovery and load."""
    return (await registry.snapshot(scope)).for_invocation()


async def build_skill_tools_with_listing(
    sandbox=None,
    ruleset: CataloguePermissions = None,
    *,
    enable_search: bool = True,
    scope_key=None,
    registry=None,
    compact: bool = False,
) -> tuple[ToolInfo, ToolInfo | None]:
    """Build the Skill loader and its conditional, same-step search companion.

    Agent resolution always supplies ``scope_key``; without one there is no
    trustworthy catalogue, so the capability is unavailable.
    """
    from skill.provider import SkillCatalogueUnavailable, skill_registry_for

    if scope_key is None:
        raise SkillCatalogueUnavailable("Skill catalogue requires a resolved user scope")
    active_registry = registry or skill_registry_for(sandbox)
    # The loader below loads from this snapshot's selections, so listing,
    # search and load all follow the same override rule.
    snapshot = await invocation_snapshot(active_registry, scope_key)
    if not snapshot.available:
        raise SkillCatalogueUnavailable(
            "; ".join(item.message for item in snapshot.diagnostics)
            or "Skill catalogue unavailable"
        )
    skills = _permitted(
        [
            {
                "name": skill.name,
                "description": skill.description,
                "source": skill.source,
                "model_invocable": skill.model_invocable,
                "provider": skill.provider_id,
                "provider_revision": skill.provider_revision,
            }
            for skill in snapshot.skills
        ],
        ruleset or [],
    )

    names = frozenset(row["name"] for row in skills if isinstance(row.get("name"), str))
    loader = _skill_tool_for_catalogue(active_registry, snapshot)
    loader = replace(loader, model_invocable_names=names)

    if compact and enable_search:
        # Search and load share the exact permission-filtered snapshot. A
        # full directory is unnecessary in every subsequent model request.
        # The portable catalogue lists host built-ins only, never this
        # snapshot's sandbox rows, so it matches the deferred steps exactly.
        return replace(loader, description=COMPACT_SKILL_DESCRIPTION), _skill_search_for(skills)

    if not skills:
        return loader, None

    complete_listing = render_listing(skills)
    hard_chars = min(_listing_hard_chars(), RESIDENT_CATALOGUE_HARD_CHARS)
    search: ToolInfo | None = None
    wire_listing = complete_listing
    from agent.model.tool_payload import proxy_token_count
    if len(complete_listing) > hard_chars or proxy_token_count(complete_listing) > LISTING_BUDGET_TOKENS:
        if enable_search:
            # Build the permission-filtered index before dropping any wire row.
            # Truncation and discovery therefore become one atomic materialization.
            search = _skill_search_for(skills)
            wire_listing = _render_bounded_listing(skills, hard_chars=hard_chars)
        else:
            raise SkillListingCompanionRequired(
                "Skill directory exceeds its hard cap without an eligible "
                "skill_search companion"
            )

    enriched_description = "\n".join([
        _BASE_DESCRIPTION, "", wire_listing,
    ])
    return replace(loader, description=enriched_description), search
