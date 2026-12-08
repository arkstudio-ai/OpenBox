"""Question tool: LLM asks user structured questions."""
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from tool.framework.tool import ToolResult, ToolContext, define_tool

QUESTION_DESCRIPTION = """\
Ask 1–4 related questions together, outside batch. Answers contain the selected labels; recommendations are never answers. \
Put any recommendation first with "(Recommended)". Free text is offered by default; omit "Other". \
For files, enable attachments; a file alone can answer. For a review, show the complete revised proposal and preserve \
unaffected terms. Reviewing content alone does not authorize generation or spending. Mark consequential approvals explicitly.\
"""


class QuestionOption(BaseModel):
    label: str
    description: str = ""
    video_seconds: list[Annotated[int, Field(gt=0, le=3600)]] | None = Field(default=None, min_length=1, max_length=200,
        description="On paid video generation review: seconds per proposed shot, for the server price.")


class QuestionItem(BaseModel):
    purpose: Literal["clarification", "review"] = Field(default="clarification",
        description="Use review for a proposal, clarification for missing information.")
    review_content: str | None = Field(default=None, max_length=24000,
        description="Full current proposal and conditions for a review.")
    requires_confirmation: bool = Field(default=False, description=(
        "True if this answer authorizes payment, publication, account access, deletion or another consequential action."))
    question: str
    header: str = ""
    options: list[QuestionOption] = []
    multiple: bool = False
    custom: bool = Field(default=True, description="Allow free text.")
    allow_attachments: bool = Field(default=False, description="Allow uploads and resource-library selection.")
    step_id: str | None = Field(default=None, max_length=32, pattern=r"^[a-z][a-z0-9_]*$", description=(
        "Guided Light page step from the session step list."))

    @model_validator(mode="after")
    def review_is_visible(self):
        if self.purpose == "review" and not (self.review_content or "").strip():
            raise ValueError("A review must include the complete current proposal in review_content")
        if self.purpose != "review" and self.review_content is not None:
            raise ValueError("Set purpose=review when supplying review_content")
        paid = [option for option in self.options if option.video_seconds]
        if paid and (self.purpose != "review" or self.multiple or len(paid) != 1 or not paid[0].label.strip()
                     or sum(option.label == paid[0].label for option in self.options) != 1):
            raise ValueError("Put video_seconds on one distinct approval option of a single-choice video review")
        return self


class QuestionArgs(BaseModel):
    questions: list[QuestionItem] = Field(min_length=1, max_length=4)


def to_questions(args: QuestionArgs) -> list:
    """The durable questions behind the tool arguments; a Light ``step_id`` rides in ``detail``."""
    from question.question import Question as QModel, QuestionOption as QOpt
    return [
        QModel(
            question=(q.review_content.strip() + "\n\n" + q.question) if q.purpose == "review" else q.question,
            header=q.header,
            options=[QOpt(label=o.label, description=o.description)
                     for o in q.options],
            multiple=q.multiple,
            custom=q.custom,
            allow_attachments=q.allow_attachments,
            requires_confirmation=q.requires_confirmation or any(o.video_seconds for o in q.options),
            detail=({**({"light": {"step_id": q.step_id}} if q.step_id else {}),
                     **next(({"video_seconds": o.video_seconds, "approve": o.label}
                             for o in q.options if o.video_seconds), {}),
                     **({"purpose": "review"} if q.purpose == "review" else {})} or None),
        )
        for q in args.questions
    ]


async def execute(args: QuestionArgs, ctx: ToolContext) -> ToolResult:
    """Ask the user questions and wait for answers."""
    from question.question import ask

    from assistant.review_guard import guard_review
    rejection = await guard_review(args, ctx)
    if rejection is not None:
        return rejection

    # A guided Light page shows its example card before any later card (light/example_gate.py).
    from light import example_gate
    held = await example_gate.before(ctx, tool="question", step_ids=[q.step_id for q in args.questions])
    if held is not None:
        return held

    questions = to_questions(args)

    # Unattended callers (API keys) get a deadline from their key policy;
    # an expired card counts as rejected and the run carries on.
    from auth.api_key import interaction_deadline_for_session
    expires_at = await interaction_deadline_for_session(ctx.session_id)

    answers = await ask(
        session_id=ctx.session_id,
        questions=questions,
        tool={"messageID": ctx.message_id, "callID": ctx.part_id} if ctx.part_id else None,
        user_id=ctx.user_id or "default",
        expires_at=expires_at,
    )

    def format_answer(answer):
        if not answer:
            return "Unanswered"
        return ", ".join(answer)

    formatted = ", ".join(
        f'"{q.question}"="{format_answer(answers[i] if i < len(answers) else None)}"'
        for i, q in enumerate(questions)
    )

    return ToolResult(
        title=f"Asked {len(args.questions)} question{'s' if len(args.questions) > 1 else ''}",
        output=f"User has answered your questions: {formatted}. You can now continue with the user's answers in mind.",
        # Both halves, so the conversation can show what was asked next to what
        # was chosen. Reconstructing the pairing from the output string means
        # parsing quotes back out of prose the model also reads.
        metadata={
            "answers": answers,
            "questions": [q.question for q in questions],
        },
    )


question_tool = define_tool(
    "question",
    description=QUESTION_DESCRIPTION,
    parameters=QuestionArgs,
    execute=execute,
    sandbox_required=False,
    parallel_safe=False,
    interaction="question",
    persisted_metadata=frozenset({"questions", "answers"}),
)
