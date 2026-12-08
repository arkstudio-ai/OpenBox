"""Server-owned cut slots for an approved creator template render."""
from __future__ import annotations

import re
from dataclasses import dataclass
from math import ceil
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from db.models.video_job import VideoJob
    from tool.framework.tool import ToolContext


@dataclass(frozen=True)
class FixedTemplate:
    prefix: str
    spans: tuple[tuple[float, float], ...]
    generation_slots: tuple[int, ...]
    spec: dict
    workflow: dict | None
    perfect_film: bool = False

    def slot_number(self, slot: str | None, legacy_shot: int | None) -> int:
        if slot is None:
            number = legacy_shot
        else:
            number = next((n for n in self.generation_slots if slot == f"cut-{n}"), None)
        if number not in self.generation_slots:
            raise ValueError("Choose a generation slot from the confirmed template plan.")
        return number

    def shot_key(self, number: int, retry: int = 0) -> str:
        base = f"{self.prefix}:shot{number}"
        return f"{base}:retry:{retry}" if retry else base

    def compose_key(self, stage: str) -> str:
        return f"{self.prefix}:{stage}"

    def missing_completed_slots(self, jobs: dict[int, tuple[int, VideoJob]]) -> list[int]:
        return [slot for slot in self.generation_slots
                if slot not in jobs or jobs[slot][1].status != "completed" or not jobs[slot][1].output_asset_id]

    def minimum_take_duration(self, number: int) -> int:
        start, end = self.spans[number - 1]
        return ceil(round(end - start, 4))

    def input_roles(self, number: int) -> list[str] | None:
        from light.media_workflow import inputs_for_shot

        refs = inputs_for_shot(self.workflow, number) if self.spec.get("mode") == "remake" else None
        return [ref["role"] for ref in refs] if refs is not None else None

    def slots(self) -> list[dict]:
        result = []
        for number in self.generation_slots:
            start, end = self.spans[number - 1]
            roles = self.input_roles(number)
            result.append({"slot": f"cut-{number}", "start_sec": start, "end_sec": end,
                           "minimum_take_sec": self.minimum_take_duration(number),
                           **({"input_roles": roles} if roles is not None else {})})
        return result


def for_form(form: dict | None) -> FixedTemplate | None:
    form = form or {}
    selected, run = form.get("media_template"), form.get("run") or {}
    spec = run.get("template_video_spec") or {}
    spans, prefix = spec.get("shot_spans"), run.get("job_prefix")
    if not selected or run.get("action") != "render" or not spans or not prefix:
        return None
    if spec.get("mode") == "replace":
        # An older, open-ended replacement has no confirmed set of cuts to replace.
        if spec.get("replacement_shots") is None:
            return None
        slots = tuple(sorted(set(spec["replacement_shots"])))
    elif spec.get("mode") == "remake":
        slots = tuple(range(1, len(spans) + 1))
    else:
        return None
    return FixedTemplate(prefix, tuple((start, end) for start, end in spans), slots, spec,
                         selected.get("workflow"), run.get("perfect_film") is True)


async def shot_jobs(ctx: ToolContext, template: FixedTemplate) -> dict[int, tuple[int, VideoJob]]:
    """Latest attempt for each exact slot of this user's current render."""
    await ctx.assert_run_current()
    return await _shot_jobs(ctx.user_id, ctx.session_id, template)


async def tool_stage(template: FixedTemplate, *, user_id: str, session_id: str) -> Literal["generate", "compose"]:
    """Use saved jobs to make the same tool choice on a new or resumed turn."""
    jobs = await _shot_jobs(user_id, session_id, template)
    return "generate" if template.missing_completed_slots(jobs) else "compose"


async def _shot_jobs(user_id: str, session_id: str, template: FixedTemplate) -> dict[int, tuple[int, VideoJob]]:
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    prefix = template.prefix + ":shot"
    async with get_db_session() as db:
        jobs = (await db.scalars(select(VideoJob).where(
            VideoJob.user_id == user_id, VideoJob.session_id == session_id,
            VideoJob.kind == "segment", VideoJob.idempotency_key.startswith(prefix, autoescape=True),
        ))).all()
    latest = {}
    for job in jobs:
        suffix = job.idempotency_key.removeprefix(prefix)
        match = re.fullmatch(r"([1-9]\d*)(?::retry:([1-9]\d*))?", suffix)
        if match:
            slot, attempt = int(match[1]), int(match[2] or 0)
            if slot in template.generation_slots and (slot not in latest or attempt > latest[slot][0]):
                latest[slot] = (attempt, job)
    return {slot: latest[slot] for slot in template.generation_slots if slot in latest}


SINGLE_CLIP_NOTE = "The single-clip instructions apply to the previous topic. Use the current fixed-template skill."


class SingleClipSkillProjection:
    """A fixed-template render replays the earlier single-clip skill as a pointer to the current one.

    The render carries the fixed-template-video skill in its instruction; the
    light-video skill a previous topic loaded would otherwise ask for one
    15-second clip in the same request. Saved history is unchanged.
    (``agent.extensions.ContextSource``, registered by ``LightPromptPlugin``.)
    """

    name = "light.fixed_template_skill"

    def needs_refresh(self, messages, *, ctx=None) -> bool:
        return False

    async def project(self, messages, *, ctx=None, session_id=None, user_id=None, for_compaction=False):
        from agent.extensions import plugin_state

        if ctx is None or for_compaction or not plugin_state(ctx, "video.fixed_template"):
            return messages
        return [_with_pointer(message) for message in messages]


def _field(part, key):
    return part.get(key) if isinstance(part, dict) else getattr(part, key, None)


def _single_clip_skill(part) -> bool:
    from core.markdown import skill_call_name

    # Current calls (and a person's /name selection) pass ``name``; older ones passed ``skill``.
    return (_field(part, "type") == "tool" and (_field(part, "canonical_tool_id") or _field(part, "tool")) == "skill"
            and skill_call_name(_field(part, "input")) == "light-video")


def _pointer(part):
    if isinstance(part, dict):
        state = part.get("state")
        return {**part, "output": SINGLE_CLIP_NOTE,
                **({"state": {**state, "output": SINGLE_CLIP_NOTE}} if isinstance(state, dict) else {})}
    update = {"output": SINGLE_CLIP_NOTE}
    if hasattr(part.state, "output"):
        update["state"] = part.state.model_copy(update={"output": SINGLE_CLIP_NOTE})
    return part.model_copy(update=update)


def _with_pointer(message):
    parts = list(message.parts or [])
    if not any(_single_clip_skill(part) for part in parts):
        return message
    return message.model_copy(update={"parts": [_pointer(part) if _single_clip_skill(part) else part
                                                for part in parts]})
