"""A running conversation beside the workshop form.

One-shot fills forget what the author said a minute ago. Here the author talks
it through over several turns, and when they ask for it the model hands back
content for the step on screen. Nothing is saved: the author presses a button
to put a suggestion into the form, reads it, and saves as usual.
"""
from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from core.log import create_logger
from db.base import get_db_session
from light import motion_workshop as workshop, motion_workshop_assist as assist, taxonomy
from light.mode import LightError

log = create_logger("light.motion_workshop_chat")
Step = Literal["source", "whitebox", "rules", "samples", "submit"]
Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]

CHAT = (
    "You are the author's co-writer, in a small chat window beside the template form. Earlier turns of this "
    "conversation are your memory: build on what the author already told you and never ask for it again. "
    "Reply briefly, two to five plain sentences, in the author's language; ask at most one question, and only "
    "when you cannot go on without the answer. "
    "How these templates work: the whitebox clip already fixes every body motion, position, shot size, camera "
    "move, cut and their timing, and the video model follows it best when the text does not compete with it. So "
    "the text only says what the whitebox cannot show: who each figure becomes, what each held object becomes, "
    "and the place in a short phrase. Never restate or describe motion, framing, camera, lighting or sound, never "
    "ask for a shop sign or a view of the whole storefront (it pulls the camera back), and keep as many figures "
    "as the whitebox has. Tell the author so when what they ask for would fight the whitebox. "
    "You cannot see any video or picture. You know only the text in the template data; when you need to know "
    "what is on screen, ask the author to describe it. "
    'Answer with JSON: {"reply":"...","rules":null,"sample":null}. reply is what you say to the author. '
    "Give rules or sample ONLY when the author asks you to write or change the form, and only for the step on "
    "screen (rules on the rules step, sample on the samples step); otherwise both are null. When you give one, "
    "it is the COMPLETE content, keeping whatever the author did not ask to change from on_screen (or the saved "
    "content), and reply says in one sentence what you wrote or changed. "
    'rules: {"core":"...","points":["..."],"directions":[{"name":"...","example":"..."}],'
    '"industry_examples":[{"name":"...","example":"..."}]}. core: one short sentence. points: one to three short '
    "phrases a merchant must not change that the whitebox alone cannot guarantee; never a point about duration, "
    "aspect ratio, framing, camera or the place. directions and industry_examples: copy the ones in on_screen "
    "unchanged and add or rewrite them ONLY when the author asks for them; when there are none and the author did "
    "not ask, leave both empty. Each is a few words; industry names come from industries. "
    'sample: {"idea":"...","mapping":{"<key>":"..."},"prompt":"..."}. mapping has every key under points. '
    "prompt is short: one sentence that the video follows <Video 1> exactly for motion, blocking, framing, camera "
    "and cuts at the template's duration and aspect ratio, then who each figure is (a few words of look and "
    "wardrobe), what each object is, and the place in a phrase. When the look changes from shot to shot (an "
    "outfit change at every cut), that is identity, not motion, and only the text can carry it: say that every "
    "hard cut lands exactly where <Video 1> cuts and the place never changes, then list the shots in order, "
    "one short line each (Shot 1: what each figure wears; Shot 2: ...), with clearly different outfits so the "
    "cut reads as a change; ask the author how many cuts the whitebox has if you do not know. "
    "A spoken line is written once as "
    "<d>[Chinese] 台词</d> with the real language name; with nothing spoken, say nobody speaks and write no <d> tag."
)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: Words


class Chat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[Message] = Field(min_length=1, max_length=40)
    step: Step
    sample_id: str | None = Field(default=None, max_length=64)
    # What the form shows right now, saved or not, so the model edits what the author is looking at.
    on_screen: dict | None = None


class _Rules(assist._Model):
    core: assist.Line
    points: list[assist.Line] = Field(min_length=1, max_length=8)
    directions: list[assist._Pair] = Field(default_factory=list, max_length=6)
    industry_examples: list[assist._Pair] = Field(default_factory=list, max_length=8)


class _Answer(assist._Model):
    reply: Words
    rules: _Rules | None = None
    sample: assist._SampleFill | None = None


def _material(data: dict, body: Chat) -> dict:
    tax = taxonomy.taxonomy()
    rules = data.get("rules") or {}
    return {
        "step_on_screen": body.step, "current_sample_id": body.sample_id, "on_screen": body.on_screen,
        "duration_sec": data.get("duration_sec"), "aspect_ratio": data.get("aspect_ratio"),
        "industries": [tax.label(industry) for industry in data.get("industries") or tax.industry_ids()],
        "whitebox_prompt": data.get("whitebox_prompt"), "whitebox_approved": bool((data.get("whitebox") or {}).get("approved")),
        "saved_rules": rules and {
            "motion_description": rules.get("action"), "speaking_windows": rules.get("speech", []),
            "core": rules.get("core"), "points": {item["key"]: item["fact"] for item in rules.get("skeleton", [])},
            "directions": rules.get("directions", []), "industry_examples": rules.get("industry_hints", {}),
            "reference_pictures": {key: (rules.get("need_names") or {}).get(key, key) for key in rules.get("needs", {})},
        },
        "saved_samples": [{key: plan.get(key) for key in ("id", "idea", "prompt", "mapping")}
                          for plan in data.get("sample_plans", [])],
    }


def _suggestion(data: dict, body: Chat, answer: _Answer) -> dict:
    """The answer's form content, in the shape the form takes; a part that does not fit is left out."""
    out: dict = {}
    saved = data.get("rules")
    try:
        if answer.rules and body.step == "rules":
            shown = body.on_screen if isinstance(body.on_screen, dict) and "skeleton" in body.on_screen else None
            base = {**(saved or {"skeleton": []}), **(shown or {})}
            filled = assist._rules(base, answer.rules)
            # A point the author already had keeps its key, so sample mappings stay attached.
            kept = {item.get("fact"): item for item in base.get("skeleton", []) if item.get("key")}
            used = {item["key"] for item in kept.values()}
            free = (f"k{index}" for index in range(1, 200) if f"k{index}" not in used)
            filled["skeleton"] = [kept.get(item["fact"]) or {**item, "key": next(free)} for item in filled["skeleton"]]
            out["rules"] = workshop._parse(workshop.Rules, filled).model_dump(mode="json")
        if answer.sample and body.step == "samples" and saved:
            out["sample"] = assist._sample(saved, answer.sample)
    except Exception as error:  # the reply still stands without the part that did not fit
        log.warning("Workshop chat suggestion dropped error=%s", type(error).__name__)
        out["dropped"] = True
    return out


async def chat(user_id: str, workspace_id: str, draft_id: str, body: Chat) -> dict:
    if body.messages[-1].role != "user":
        raise workshop._error("请先说点什么。", 422)
    await taxonomy.refresh()
    async with get_db_session() as db:
        row = await workshop._owned(db, user_id, workspace_id, draft_id)
        data = dict(row.data)
        ctx = await workshop._ctx(db, row)
    try:
        async with asyncio.timeout(assist.TIMEOUT_SECONDS):
            answer = await assist._ask(ctx, CHAT, _material(data, body), _Answer,
                                       [message.model_dump() for message in body.messages])
    except TimeoutError as error:
        raise LightError("MOTION_WORKSHOP_ASSIST", "模型暂时没有返回结果，请重试。", 504) from error
    return {"reply": answer.reply, **_suggestion(data, body, answer)}
