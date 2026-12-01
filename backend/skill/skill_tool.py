"""Skill tool: load and inject skill content."""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from core.log import create_logger
from skill.invocation import catalogue_policy
from tool.framework.tool import ToolResult, ToolContext, ToolInfo, define_tool

log = create_logger("tool.skill")

if TYPE_CHECKING:
    from permission.permission import CataloguePermissions
    from skill.provider import SkillCatalogSnapshot, SkillDefinition, SkillRegistry


class SkillArgs(BaseModel):
    skill: str = Field(description="Name of the skill to load")
    args: str = Field(default="", description="Optional arguments for the skill")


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
- Use the skill name as the parameter (e.g., "dev-browser")
- Skills can accept optional arguments via the args parameter
- At the start of a new user request continuing a skill's workflow, reload that skill: an earlier turn's instructions may precede an application update. Reuse the loaded instructions within the current request.
- When a user references a "slash command" or "/<something>", it may map to a skill — use this tool to load it
- The skill content will be returned in the tool output for you to follow"""

COMPACT_SKILL_DESCRIPTION = (
    "Choose a matching workflow from available_skills, or use skill_search to discover other permitted workflows. "
    "Load it by exact name before acting. Reuse its instructions within the request. "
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


def _tuning(name: str, workspace_id: str | None) -> bool:
    from core.config import agent_tuning_enabled

    return agent_tuning_enabled(name, workspace_id or None)


# Never worth naming: the model cannot act on them and they crowd out the files
# that matter. A single skill with a node_modules tree contributed 890 entries,
# which is what a 50-line listing gets spent on if nothing filters it.
_SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv",
              "dist", "build", ".next", ".cache"}


def _host_files(base: str, limit: int = 20) -> list[str]:
    """Files bundled beside a host skill's SKILL.md, sampled.

    SKILL.md itself is excluded — its content is inlined right above the
    listing. So are dotfiles and macOS AppleDouble stubs (._foo), which appear
    whenever a skill has been zipped on a Mac.
    """
    from pathlib import Path
    try:
        out = []
        root = Path(base)
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(root)
            if any(p in _SKIP_DIRS for p in rel.parts):
                continue
            if any(p.startswith(".") for p in rel.parts):
                continue
            if rel.name == "SKILL.md":
                continue
            out.append(str(rel))
            if len(out) >= limit:
                break
        return out
    except OSError:
        return []


def _host_bundle_note(name: str, path: str) -> list[str]:
    """Built-in instructions live on the host; their runtime files ship in the sandbox."""
    from pathlib import Path
    builtin = Path(__file__).resolve().parents[1] / ".openbox" / "skills"
    candidate = Path(path).resolve()
    if candidate.parent == builtin and candidate.name == name:
        from core.markdown import parse_frontmatter

        metadata, _ = parse_frontmatter((candidate / "SKILL.md").read_text(encoding="utf-8"))
        names = metadata.get("inline-references", [])
        if names:
            if not isinstance(names, list):
                raise ValueError("inline-references must list Markdown files under references/")
            notes = ["Use the following bundled reference guides when following this skill."]
            for filename in names:
                if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith(".md"):
                    raise ValueError("Invalid built-in Skill reference filename")
                reference = (candidate / "references" / filename).resolve()
                if not reference.is_relative_to(candidate):
                    raise ValueError("Built-in Skill reference outside its bundle")
                notes.append(reference.read_text(encoding="utf-8"))
            return notes
        return [f"The instructions above are the application's current built-in {name} skill.",
                f"Its bundled runtime files are deployed at /opt/openbox/skills/{name}/ in the sandbox.",
                "Use the exact documented script/reference paths there. If one is missing, report the missing dependency; do not search other directories."]
    return ["This skill is installed on the backend host, not in",
            "your workspace. The files below ship with it but are",
            "NOT readable from here — follow the instructions above",
            "without trying to open them."]


def _skill_digest(block: str) -> str:
    """SHA-256 of the effective ``<skill_content>`` block the model receives.

    Covers the body after ``$ARGUMENTS`` substitution plus the base directory
    and file listing. Per-call state appended after the block (browser
    readiness) is not part of it.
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
            if arguments.get("skill") != name:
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


def _skill_block_or_unchanged(
    name: str,
    output_parts: list[str],
    ctx: ToolContext,
    *,
    require_full_body: bool = False,
) -> tuple[list[str], dict]:
    """A5: keep the body, or replace it with a short pointer when unchanged.

    The digest is always reported. Only with agent_tuning.skill_reload_dedupe
    on, and only when the newest visible copy has the same digest, does the
    reply drop the body. The title keeps its "Loaded skill" prefix, which the
    Light skill gate reads.
    """
    digest = _skill_digest("\n".join(output_parts))
    metadata: dict = {"skill_sha256": digest}
    from agent.extensions import plugin_state
    selected = plugin_state(ctx, "skill.selected", {})
    if not require_full_body and (selected.get(name) == digest or (
        _tuning("skill_reload_dedupe", getattr(ctx, "workspace_id", None)) and visible_copy_digest(ctx._history_view, name) == digest
    )):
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


async def execute(args: SkillArgs, ctx: ToolContext) -> ToolResult:
    """Load a skill and inject its content.

    A project skill on the backend host is the checked-out application's
    authoritative workflow and therefore overrides a stale copy baked into a
    remote sandbox. User/global skills keep the original container-first
    behaviour because the sandbox copy is the one whose bundled files the
    agent can reach.
    """
    return await _execute_skill(args, ctx)


async def _execute_skill(
    args: SkillArgs,
    ctx: ToolContext,
    *,
    registry: "SkillRegistry | None" = None,
    snapshot: "SkillCatalogSnapshot | None" = None,
) -> ToolResult:
    """Load through an exact provider snapshot, or the legacy host helper.

    Agent-resolved tool definitions always supply ``registry`` and
    ``snapshot``.  The fallback remains for direct API/tests built against the
    historical module-level ``skill_tool``.
    """
    if registry is not None and snapshot is not None:
        from agent.extensions import plugin_state

        # Only an authenticated selection awaiting this ordinary tool approval
        # can use the user surface. Model-supplied arguments never grant it.
        handoff = plugin_state(ctx, "skill.selection_approvals", {}).get(args.skill)
        if handoff is not None and not args.args:
            requested, part = handoff
            explicit = snapshot.for_explicit_input()
            if explicit.selection(args.skill) != requested:
                return _unavailable(args.skill)
            from skill.selection import _load_pinned
            bodies = await _load_pinned(ctx, part, [args.skill], registry, explicit)
            return bodies.get(args.skill) or _unavailable(args.skill)
        selected = await load_selected_skill(args.skill, ctx, registry, snapshot, surface="model")
        if isinstance(selected, ToolResult):
            return selected
        return await render_skill(selected, args, ctx, snapshot=snapshot)

    content = None
    base_dir = ""
    files: list[str] = []
    host_only = False
    container_error: str | None = None

    from skill.skill import get_skill
    local_skill = await get_skill(args.skill)

    # The project checkout is what local development and browser testing are
    # validating. Letting an older /opt/openbox copy win made edits appear to
    # have no effect until somebody redeployed the cloud desktop.
    if local_skill and local_skill.source == "project":
        if not getattr(local_skill, "model_invocable", True):
            return _unavailable(args.skill)
        content = local_skill.content
        host_only = True
        files = _host_files(local_skill.path) if local_skill.path else []
        log.info(
            f"Using authoritative {local_skill.source} host copy of skill {args.skill!r}; it overrides any "
            "sandbox copy"
        )

    # Try loading from the container when no project-local override exists.
    if not content and ctx.sandbox:
        try:
            skill_data = await ctx.sandbox.get_skill(args.skill)
            if not catalogue_policy(skill_data)["model_invocable"]:
                return _unavailable(args.skill)
            content = skill_data.get("content", "")
            base_dir = skill_data.get("base_dir", "")
            files = skill_data.get("files", [])
            # Invariant: no field in a skill file, from any source, may change
            # the agent's callable tool set. Container skills are untrusted
            # user data, so keep a diagnostic for obsolete declarations but
            # discard them at this parsing boundary.
            from core.markdown import parse_frontmatter
            metadata, _ = parse_frontmatter(content)
            declaration_keys = {
                key
                for key in ("allowed-tools", "allowed_tools", "tools")
                if key in skill_data or key in metadata
            }
            if declaration_keys:
                log.debug(
                    f"Ignoring documentary tool fields from untrusted container skill "
                    f"{args.skill!r}: {', '.join(sorted(declaration_keys))}"
                )
        except Exception as e:
            # Kept, not swallowed: an unreachable container and a genuinely
            # missing skill need different answers. Reporting "not found" for a
            # dropped tunnel tells the model to give up on a skill that exists.
            import httpx

            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                # The real SandboxClient raises for a missing /skills/{name}.
                # A 404 is a normal catalogue miss, not evidence that the
                # WUYING tunnel or action server is unavailable.
                log.debug(f"Container has no skill named {args.skill!r}")
            else:
                container_error = str(e) or e.__class__.__name__
                log.debug(f"Container lookup for skill {args.skill!r} failed: {e}")

    # Fall back to local skills
    if not content:
        skill = local_skill
        if not skill:
            if container_error:
                return ToolResult(
                    title=f"Could not reach the container to load: {args.skill}",
                    output=(
                        f"The skill could not be loaded because the container was "
                        f"unreachable: {container_error}\n"
                        f"No skill named '{args.skill}' exists on the backend host "
                        f"either, so this may still be a valid skill. This is an "
                        f"infrastructure failure, not a missing skill — retrying "
                        f"may work."
                    ),
                    metadata={"error": "container_unreachable"},
                )
            return ToolResult(
                title=f"Skill not found: {args.skill}",
                output=f"No skill named '{args.skill}' found.",
            )
        if not getattr(skill, "model_invocable", True):
            return _unavailable(args.skill)
        content = skill.content
        # A host skill's bundled files live on the backend, which the agent's
        # tools cannot see — they run in the sandbox. Name them, but do not hand
        # over a path the model would only fail to read.
        host_only = True
        files = _host_files(skill.path) if skill.path else []

    from skill.provider import SkillDefinition
    selected = SkillDefinition(name=args.skill, description="", source="", content=content,
        path=str(local_skill.path) if host_only and local_skill and local_skill.path else "",
        base_dir=base_dir, files=tuple(files))
    return await render_skill(selected, args, ctx)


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
            metadata={"error": "skill_provider_unreachable"},
        )

    if skill is None or not getattr(skill, flag):
        return _unavailable(name)

    return skill


@dataclass
class SkillContent:
    text: str
    lines: list[str]
    files: list[str]
    host_only: bool

    @property
    def digest(self):
        return _skill_digest("\n".join(self.lines))


def prepare_skill_content(skill: SkillDefinition, args: SkillArgs, *, scoped: bool) -> SkillContent:
    """Build the exact stable instruction block, including any inline reference files."""
    content = skill.content
    if args.args:
        content = content.replace("$ARGUMENTS", args.args)
    base_dir = skill.base_dir
    files = list(skill.files)
    host_only = bool(skill.path and not base_dir)
    if host_only and scoped:
        files = _host_files(skill.path)

    output_parts = [
        f'<skill_content name="{html.escape(args.skill, quote=True)}">',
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
            output_parts.extend(_host_bundle_note(args.skill, skill.path))
        output_parts.append("<skill_files>")
        output_parts.extend(f"  {filename}" for filename in files[:50])
        if len(files) > 50:
            output_parts.append(f"  ... and {len(files) - 50} more files")
        output_parts.append("</skill_files>")
    output_parts.append("</skill_content>")
    return SkillContent(content, output_parts, files, host_only)


async def render_skill(skill: SkillDefinition, args: SkillArgs, ctx: ToolContext, *,
                       snapshot: SkillCatalogSnapshot | None = None, prepared: SkillContent | None = None) -> ToolResult:
    block = prepared or prepare_skill_content(skill, args, scoped=snapshot is not None)
    output_parts, digest_metadata = _skill_block_or_unchanged(args.skill, block.lines, ctx, require_full_body=prepared is not None)
    if args.skill == "dev-browser":
        output_parts = [*output_parts, "", await _browser_readiness(ctx)]
        if guidance := _browser_workflow_guidance(ctx):
            output_parts.append(guidance)
    await _record_skill_loaded(args.skill, block.text, output_parts, block.files, block.host_only, ctx)
    return ToolResult(
        title=_loaded_title(args.skill, digest_metadata),
        output="\n".join(output_parts),
        metadata={**digest_metadata, **({"provider": skill.provider_id, "provider_revision": skill.provider_revision,
                                        "catalog_revision": snapshot.revision} if snapshot is not None else {})},
    )


async def _record_skill_loaded(name, content, output_parts, files, host_only, ctx):
    from agent.recording import context_of, current, record
    trace = context_of(ctx) or current()
    if trace:
        await record("skill.loaded", {"name": name, "content": content,
            "effective_content": "\n".join(output_parts),
            "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "source": "backend_host" if host_only else "sandbox", "files": files,
            "status": "completed"}, context=trace)


async def portable_skill_prompt(ruleset: CataloguePermissions, workspace_id: str | None, *, snapshot=None) -> str:
    catalogue = await resident_skill_catalogue(ruleset, snapshot=snapshot)
    return f"{RESIDENT_CATALOGUE_LEAD}\n{catalogue}" if catalogue else ""


def _skill_tool_for_snapshot(
    registry: "SkillRegistry",
    snapshot: "SkillCatalogSnapshot",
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
        supersede_key="skill",
        resident_prompt=resident,
    )


def _browser_workflow_guidance(ctx: ToolContext) -> str:
    """Current platform routing, independent of an older installed Skill body.

    This is guidance for already materialized tools, never a reveal or grant.
    Check both the exact-step frontier and its frozen execution definitions.
    """
    required = {"browser_action", "bash", "view_image"}
    available, lookup = ctx.available_tools, ctx._tool_execution_lookup
    if (available is None or lookup is None or not required <= available
            or any(getattr(lookup.get(name), "id", None) != name for name in required)):
        return ""
    return (
        "<browser_workflow>\n"
        "Current platform workflow: prefer browser_action for a focused browser step. "
        "It returns page state and the screenshot together; the shell examples above remain fallback references. "
        "Supply page (the persistent page name) and script (a TypeScript async function body). "
        "The tool supplies page, client and pageName; omit shell wrappers, imports, connect/disconnect "
        "and separate screenshot/view_image calls. Group known dependent actions and use targeted waits. "
        "An empty script observes an existing named page. After a failed action, inspect current state "
        "before deciding whether to retry. All existing tool permissions still apply.\n"
        "</browser_workflow>"
    )


async def _browser_readiness(ctx: ToolContext) -> str:
    """Bring up the browser this user chose, and say which one they got.

    Done at skill-load time so the model never writes a script against a
    browser that is not there. The fallback matters most: when someone has
    asked for their own browser but the extension is not connected, the run
    continues on the cloud desktop's Chrome rather than failing — the model
    just has to know, because the two have different logins.
    """
    from session.browser_pref import get_browser_mode, relay_mode

    preference = await get_browser_mode(ctx.user_id)
    if not ctx.sandbox:
        return f"<browser_mode>preference={preference}; no sandbox, browser unavailable</browser_mode>"

    try:
        from sandbox.browser import ensure_browser
        state = await ensure_browser(ctx.sandbox, ctx.session_id, relay_mode(preference))
    except Exception as e:
        from sandbox.diag import summarize_error
        log.warning(f"browser readiness failed: {e}")
        return (
            f"<browser_mode>preference={preference}; the browser could not be started: "
            f"{summarize_error(e)}. Report this rather than retrying blindly.</browser_mode>"
        )

    effective = state.get("mode", "unknown")
    lines = [
        "<browser_mode>",
        f"  preference: {preference}",
        f"  running as: {effective}",
    ]
    if state.get("fallback_reason"):
        lines.append(f"  fallback reason: {state['fallback_reason']}")
    if effective == "local":
        lines.append("  This is the cloud desktop's Chrome — it does NOT have the user's logins.")
        from sandbox.browser import is_headless
        if is_headless(state.get("chrome")):
            lines.append(
                "  It is an isolated HEADLESS browser, started before a graphical session was available. "
                "Use dev-browser for navigation, input, clicks and page screenshots. "
                "It is NOT visible to computer screenshots and does not share the desktop user's logins. "
                "Do not claim the visible cloud desktop is ready, or close this browser without asking."
            )
        else:
            lines.append(
                "  It runs on this desktop, so if a native dialog blocks a script you can "
                "dismiss it with the `computer` tool and resume (see the skill's handoff section)."
            )
        lines.append(
            "  If a captcha or risk-control page blocks you, do not try to pass it: call "
            "`desktop_takeover` — the user can solve it on this same desktop."
        )
        if preference == "remote":
            lines.append(
                "  The user asked for their own browser, but the extension is not connected, "
                "so this fell back. Tell them if the task needs their accounts."
            )
    elif effective == "extension":
        lines.append("  This is the user's OWN Chrome, with their real sessions.")
        lines.append(
            "  It runs on the user's machine, so `computer` cannot see or touch it. "
            "If a native dialog blocks a script, tell the user what to dismiss. "
            "If a captcha or risk-control page blocks you, call `desktop_takeover`; "
            "the user solves it in their own browser."
        )
    lines.append("</browser_mode>")
    return "\n".join(lines)


skill_tool = define_tool(
    "skill",
    description=_BASE_DESCRIPTION,
    parameters=SkillArgs,
    execute=execute,
    sandbox_required=False,
    # The newest copy of each Skill body is never pruned; an older copy of the
    # same Skill is superseded and may be (agent/compaction.py, A6).
    never_prune=True,
    supersede_key="skill",
    resident_prompt=portable_skill_prompt,
)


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
    """The permission-filtered catalogue of host built-in Skills.

    Reads only the backend's own checkout (``skill.skill``'s cached host
    scan, the ``host-builtin`` roots). Skills installed in the sandbox stay
    out: their text is untrusted and listing them would mean a tunnel read
    on every step. Returns "" when nothing is permitted or the scan fails, so
    the caller can still advertise skill_search.
    """
    try:
        from skill.skill import list_skills

        winners = (None if snapshot is None else
                   {(row.name, row.path) for row in snapshot.skills if row.model_invocable})
        host = [
            {"name": skill.name, "description": skill.description}
            for skill in await list_skills()
            if skill.source == "project" and getattr(skill, "model_invocable", True)
            and (winners is None or (skill.name, skill.path) in winners)
        ]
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
        return [item for item in index if item[0] == args.name][:1]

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
    max_calls = max(1, int(ctx._capability_max_search_calls))
    max_reveals = max(1, int(ctx._capability_max_reveals))
    max_result_chars = max(100, int(ctx._capability_max_result_chars))
    if ctx._capability_search_calls >= max_calls:
        return ToolResult(
            title="Skill search limit reached",
            output="This step already used the bounded capability-search limit.",
            metadata={"blocked": True},
        )
    ctx._capability_search_calls += 1

    remaining_ids = max_reveals - len(ctx._capability_revealed_ids)
    remaining_chars = max_result_chars - ctx._capability_result_chars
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
        if f"skill:{item[0]}" not in ctx._capability_revealed_ids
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
    ctx._capability_revealed_ids.update(
        f"skill:{name}" for name, _hint in selected
    )
    ctx._capability_result_chars += len(output)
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
            "Returns at most five names and short hints; use skill(skill=...) next to "
            "load the selected instructions."
        ),
        parameters=SkillSearchArgs,
        execute=search,
        sandbox_required=False,
        parallel_safe=False,
        discovery_hint="Find a permitted Skill whose name is not in the bounded listing.",
    )


# The lazy registry entry and the permitted index have the same provider schema.
skill_search_tool = _skill_search_for([])


async def _collect_permitted_skills(sandbox=None, ruleset: CataloguePermissions = None) -> list[dict]:
    """Collect unscoped callers' host and container metadata before filtering it."""
    skills: list[dict] = []

    if sandbox:
        try:
            container_skills = await sandbox.list_skills()
            if isinstance(container_skills, list):
                skills.extend(container_skills)
        except Exception:
            pass

    try:
        from skill.skill import list_skills as list_local_skills
        local = await list_local_skills()
        container_positions = {
            cs.get("name"): index for index, cs in enumerate(skills) if cs.get("name")
        }
        for s in local:
            entry = {
                "name": s.name,
                "description": s.description,
                "source": s.source,
                "model_invocable": getattr(s, "model_invocable", True),
            }
            position = container_positions.get(s.name)
            if position is not None:
                if s.source == "project":
                    skills[position] = entry
                    log.info(
                        f"Skill {s.name!r} exists in both the sandbox and project; "
                        "using the project host copy"
                    )
                else:
                    log.info(
                        f"Skill {s.name!r} exists in both the sandbox and on the "
                        "host; using the sandbox copy"
                    )
                continue
            container_positions[s.name] = len(skills)
            skills.append(entry)
    except Exception:
        pass

    return _permitted(skills, ruleset or [])


async def workspace_snapshot(registry, scope, workspace_id):
    """Use the same override rule for tool discovery and explicit user selections."""
    from skill.precedence import precedence_for
    precedence = precedence_for(workspace_id)
    if precedence == "legacy":
        return await registry.snapshot(scope)
    return await registry.snapshot(scope, precedence=precedence)


async def build_skill_tools_with_listing(
    sandbox=None,
    ruleset: CataloguePermissions = None,
    *,
    enable_search: bool = True,
    scope_key=None,
    registry=None,
    compact: bool = False,
    workspace_id: str | None = None,
) -> tuple[ToolInfo, ToolInfo | None]:
    """Build the Skill loader and its conditional, same-step search companion.

    The workspace selects the Skill precedence rule within this scope.
    """
    snapshot = None
    active_registry = registry
    if scope_key is not None:
        from skill.provider import SkillCatalogueUnavailable, skill_registry_for

        active_registry = active_registry or skill_registry_for(sandbox)
        # The loader below loads from this snapshot's selections, so listing,
        # search and load all follow the same override rule. The legacy call
        # is unchanged so registries without the keyword keep working.
        snapshot = await workspace_snapshot(active_registry, scope_key, workspace_id)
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
    else:
        skills = await _collect_permitted_skills(sandbox, ruleset)

    if active_registry is not None and snapshot is not None:
        loader = _skill_tool_for_snapshot(active_registry, snapshot)
    else:
        names = {row["name"] for row in skills if isinstance(row.get("name"), str)}

        async def legacy_load(args, ctx):
            name = args.get("skill") if isinstance(args, dict) else None
            if isinstance(name, str) and name not in names:
                return _unavailable(name)
            return await skill_tool.execute(args, ctx)

        loader = replace(skill_tool, execute=legacy_load)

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


async def build_skill_tool_with_listing(
    sandbox=None,
    ruleset: CataloguePermissions = None,
    *,
    scope_key=None,
    registry=None,
) -> ToolInfo:
    """Compatibility helper that never truncates without returning a search tool."""
    tool, _search = await build_skill_tools_with_listing(
        sandbox,
        ruleset,
        enable_search=False,
        scope_key=scope_key,
        registry=registry,
    )
    return tool
