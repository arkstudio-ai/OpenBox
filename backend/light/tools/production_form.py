"""Keep an Agent edit on the guided mobile form of this very conversation."""
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agent.extensions import plugin_state
from light import production
from light.mode import LightError
from light.production_form import FormFields
from tool.framework.tool import ToolContext, ToolResult, define_tool
from light.tools import LIGHT_RESULT_METADATA


class SpokenWindow(BaseModel):
    """Variable lines spoken sequentially within a window of the effective edit."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    line: str = Field(min_length=1, max_length=2400)
    repetitions: int = Field(default=1, ge=1, le=32)

    def fits(self, target):
        if not (0 <= self.start < self.end <= target + 0.05):
            return False
        # Generous ceiling for unmistakably overcrowded lines. The director also
        # assesses delivery, pauses and languages without word boundaries.
        han = len(re.findall(r"[\u3400-\u9fff]", self.line))
        other_words = len(re.findall(r"[^\W_]+", re.sub(r"[\u3400-\u9fff]", " ", self.line)))
        minimum = (han / 7 + other_words / 4) * self.repetitions
        return minimum <= self.end - self.start + 0.05


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["update", "propose", "check_copy"] = "update"
    revision: int = Field(ge=1)
    changes: FormFields
    spoken_windows: list[SpokenWindow] = Field(default_factory=list, max_length=512)
    summary: str = Field(default="", max_length=300)


async def execute(args: Args, ctx: ToolContext) -> ToolResult:
    changes = args.changes.model_dump(exclude_none=True)
    if (not changes and args.action != "check_copy") or (args.action == "propose" and not args.summary.strip()):
        return ToolResult(title="Draft unchanged", output="Provide the changed fields and a summary for a proposal.")
    try:
        if args.action == "check_copy":
            if any(not w.fits(plugin_state(ctx, "video.target_duration", 0) or 0) for w in args.spoken_windows):
                return ToolResult(title="Copy exceeds speaking time", output=(
                    "Check the effective slot and every repetition. Supply a fitting shorter script, its spoken windows "
                    "and the reason with check_copy; the App will show the proposal before generating."))
            message = await production.check_template_copy(ctx, args.revision, changes, args.summary.strip())
            return ToolResult(title="Template copy checked", output=message)
        revision = await production.update_from_agent(
            ctx, revision=args.revision, changes=changes, proposal=args.summary.strip() if args.action == "propose" else None,
        )
    except LightError as exc:
        return ToolResult(title="Draft unchanged", output=str(exc), metadata={"blocked": True, "code": exc.code})
    return ToolResult(title="Draft saved", output=f"Saved {args.action} to the current form, revision {revision}.",
                      metadata={"revision": revision, "action": args.action})


light_production_form_tool = define_tool(
    "light_production_form", agents={"build"}, description=(
        "Save editable copy/dish rows or a requested change to the current production form. Use action=propose "
        "with a user-facing summary for an unapproved proposal. Provide the exact current form revision. "
        "Only include changed fields. This tool changes the draft, and never generates or publishes media."
    ), parameters=Args, execute=execute, sandbox_required=False, parallel_safe=False,
    persisted_metadata=LIGHT_RESULT_METADATA,
)
