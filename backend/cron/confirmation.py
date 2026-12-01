"""Bind a chat-created schedule to the exact proposal on its durable card."""
from __future__ import annotations

import json

from cron.i18n import resolve_locale, text
from cron.types import CronJobCreate
from question.question import Question, QuestionOption, ask


async def request_creation(ctx, create: CronJobCreate):
    from auth.api_key import interaction_deadline_for_session
    from cron.validation import validate_create
    await validate_create(ctx.user_id, create)
    locale = await resolve_locale(ctx.user_id)
    schedule = create.schedule
    if schedule.kind == "cron":
        spec = f"{schedule.expr} ({schedule.tz})"
        fields = schedule.expr.split()
        if len(fields) == 5 and fields[0].isdigit() and fields[1].isdigit() and fields[2:4] == ["*", "*"]:
            day = {"*": "schedule_daily", "1-5": "schedule_workdays", "MON-FRI": "schedule_workdays",
                   "1": "schedule_monday", "MON": "schedule_monday"}.get(fields[4].upper())
            if day:
                spec = f"{text(locale, day)} {int(fields[1]):02d}:{int(fields[0]):02d} · {spec}"
        if schedule.expr.split()[0] == "0":
            spec += "\n" + text(locale, "schedule_spread")
    else:
        spec = text(locale, "schedule_interval", minutes=schedule.every_ms // 60_000)
    body = f"{create.name}\n{spec}\n\n{create.task_prompt}"
    if create.template:
        body += "\n\n" + text(locale, "template_block") + "\n" + json.dumps(
            create.template, ensure_ascii=False, indent=2)
    approve = text(locale, "schedule_approve")
    await ask(ctx.session_id, [Question(header=text(locale, "scheduled_task"), question=body,
        requires_confirmation=True, custom=False,
        options=[QuestionOption(label=approve), QuestionOption(label=text(locale, "schedule_change"))])],
        tool={"messageID": ctx.message_id, "callID": ctx.part_id}, user_id=ctx.user_id,
        expires_at=await interaction_deadline_for_session(ctx.session_id),
        continuation={"kind": ScheduleCreation.kind, "create": create.model_dump(mode="json"),
                      "approve": approve, "workspace_id": ctx.workspace_id})


class ScheduleCreation:
    kind = "cron_create"
    tools = ("cron",)

    async def apply_locked(self, db, session, row, answer):
        stored = row.continuation
        if row.status != "answered" or answer.answers != [[stored["approve"]]]:
            return {"title": "Schedule not created", "output": "No job was created. Ask about the revised schedule if needed.",
                    "metadata": answer.metadata}, []
        from cron.service import cron_service
        from cron.validation import validate_create
        create = CronJobCreate.model_validate(stored["create"])
        if session.project_id != create.project_id or session.workspace_id != stored["workspace_id"]:
            raise ValueError("The project for this schedule has changed. Request a fresh confirmation.")
        await validate_create(row.user_id, create)
        job = await cron_service.add_locked(db, row.user_id, create, session.workspace_id)
        return {"title": f"Created: {create.name}", "output":
            f"Cron job created. ID: {job['id']}\nNext run: {job['next_run_at']}",
            "metadata": {**answer.metadata, "job_id": job["id"]}}, []
