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
from light import motion_workshop as workshop, motion_workshop_assist as assist, motion_workshop_media as media, taxonomy
from light.media_motion_spec import LEGACY_IMAGE_KEYS, MAX_REFERENCE_IMAGES, MAX_SEGMENTS
from light.mode import LightError

log = create_logger("light.motion_workshop_chat")
Step = Literal["source", "whitebox", "rules", "samples", "submit"]
Clip = Literal["source", "whitebox", "sample"]
# What can be listened to: the original, the sample on screen, or an attached video by its file name.
Heard = Annotated[str, StringConstraints(min_length=1, max_length=255)]
SENTENCES = 120
LOOK_TIMEOUT_SECONDS = 240
MAX_ATTACHMENTS = 6
# Pictures go to the model with the message; the longest side is capped to keep the request small.
PICTURE_SIDE = 1600
TEXT_CHARS = 20000
# Bookkeeping the author never sees on the page.
_HIDDEN = {"active", "last_request", "generated_sample_images", "sample_image_attempts", "sample_fallbacks",
           "whitebox_fallback", "last_unknown_resolution", "reopened", "rules", "sample_plans", "samples",
           "sample_segment_results"}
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
    "The template data holds everything the author has filled in on every step of the page (page), the form as "
    "it stands on screen right now (on_screen), and every sample with its status, transcript and review. Read it "
    "before you answer, and point at what is actually written there when the author asks what is wrong. "
    "You can also have the clips watched for you: the original (source), the whitebox, and the generated sample "
    "on screen. videos holds the reports of clips already watched: beats with their seconds, how it is shot, "
    "who and what is in it, and hard_cuts_at_sec, the seconds where the picture cuts, measured from every "
    "frame (shots = cuts + 1; trust it for how many cuts there are and when; a very soft cut can be missed). "
    "The rest of a report comes from about one frame per second, so what happens inside a very short shot can "
    "be missed; say so when it matters. When a sample's cuts differ from the whitebox's in number or timing, "
    "say so plainly with the seconds, and never write a number of shots or cuts in a prompt that disagrees with "
    "the whitebox's hard_cuts_at_sec. When the author asks what a "
    "clip shows, how clips differ, why a sample came out unlike the whitebox, how many cuts there are, or "
    "anything else you cannot answer without watching, and the clip is in can_watch but not in videos, set look "
    'to the clips you need, e.g. "look":["whitebox","sample"], with a one-sentence reply saying you are '
    "watching; you will be asked again with the reports. Never guess what a clip shows, and never set look for a "
    "clip that is already in videos. "
    "Watching does not hear the sound. To know what is said, set listen to the names in can_listen you need "
    '("source", "sample", or an attached video\'s file name), e.g. "listen":["source"], with a one-sentence '
    "reply saying you are listening; heard then holds what was said, sentence by sentence with seconds. For the "
    "source, the seconds count from the start of the part the template uses (segment gives the segment and "
    "segment_from_sec the seconds within it). Listening costs the author a little, so do it only when the words "
    "matter to the answer (the lines, who speaks when, whether a sample says the right thing), never for a clip "
    "already in heard, and never guess spoken words you have not heard. "
    'Answer with JSON: {"reply":"...","look":[],"listen":[],"rules":null,"sample":null}. reply is what you say to the author. '
    "Give rules or sample ONLY when the author asks you to write or change the form, and only for the step on "
    "screen (rules on the rules step, sample on the samples step); otherwise both are null. When you give one, "
    "it is the COMPLETE content, keeping whatever the author did not ask to change from on_screen (or the saved "
    "content), and reply says in one sentence what you wrote or changed. "
    "rules is the whole adaptation-rules form, and you decide every part of it yourself from the clips, the "
    "page and the conversation; nothing is left for the author to add by hand unless they say so: "
    '{"core":"...","points":[{"fact":"...","limit":null,"segment":null}],"directions":[{"name":"...",'
    '"example":"..."}],"industry_examples":[{"name":"...","example":"..."}],"pictures":[{"key":null,'
    '"name":"...","required":false}],"motion":"","speaking":[{"from_sec":0,"to_sec":3,"speaker":"..."}],'
    '"segments":null}. core: one short sentence. points: one to five things a merchant must not change that '
    "the whitebox alone cannot guarantee; never a point about duration, aspect ratio, framing, camera or the "
    "place; limit is an optional short note on what the picture must or must not show for that point; segment "
    "is the 1-based segment the point belongs to when the template has several segments, or null for all. "
    "directions: zero to three ways a merchant could retell it (e.g. a reversal, a contrast), each with a "
    "one-line example; give them when they would help a merchant, [] when the template is plain enough "
    "without. industry_examples: one line for each of the template's industries where the template fits, "
    "names taken from industries, [] when none fits. pictures: the reference pictures a merchant uploads, "
    "zero to eight, each named in a few words (the lead, the dish, the shopfront) and required only when the "
    "sample cannot be made without it; keep the key of a picture already in on_screen needs, null for a new "
    "one. motion: an optional one-line note on the action, usually empty because the whitebox carries it. "
    "speaking: the windows (seconds) when someone talks and who, read from the clips' reports, [] when nobody "
    "talks. When duration_sec is over 15 the template has several segments: then give segments, one "
    '{"motion":"","speaking":[...]} per segment in order with seconds counted from that segment\'s start, and '
    "leave motion and speaking null. Set a part to null only to keep exactly what on_screen has. Each name and "
    "example is a few words. "
    'sample: {"idea":"...","mapping":{"<key>":"..."},"prompt":"...","lines":[]}. mapping has every key under points. '
    "prompt is short: one sentence that the video follows <Video 1> exactly for motion, blocking, framing, camera "
    "and cuts at the template's duration and aspect ratio, then who each figure is (a few words of look and "
    "wardrobe), what each object is, and the place in a phrase. When the look changes from shot to shot (an "
    "outfit change at every cut), that is identity, not motion, and only the text can carry it: say that every "
    "hard cut lands exactly where <Video 1> cuts and the place never changes, then list the shots in order, "
    "one short line each (Shot 1: what each figure wears; Shot 2: ...), with clearly different outfits so the "
    "cut reads as a change; ask the author how many cuts the whitebox has if you do not know. "
    "When duration_sec is over 15 the template has several segments, each with its own whitebox clip, and the "
    'sample is {"idea":"...","continuity":"...","segments":[{"mapping":{"<key>":"..."},"prompt":"...","lines":[]}]} with '
    "one entry per segment in order (segment_seconds gives their lengths): continuity says in a sentence who "
    "each figure is, what they wear and the place, shared by every segment; each segment's prompt follows that "
    "segment's own <Video 1> exactly, says only what is particular to it (its objects, its lines) at that "
    "segment's length, and its mapping has every key listed for it under segment_points. "
    "The author may attach files to a message: pictures you see directly with the message, and for videos and "
    "documents the attachments field holds a report or the text, by file name. Use them as the author's "
    "material (a product photo, a reference look, a script) and say what you took from them. "
    "lines (for the sample, or for each segment) is what the protagonist says out loud, one entry per "
    "utterance in order, the exact words in the language spoken, plain text without tags or quotes; it fills "
    "the form's spoken-lines box, and [] ticks no-speech, so give the lines whenever someone should talk. Do "
    "not repeat the words in prompt: the system writes them into the video prompt from lines. Only the "
    "protagonist can speak in a sample. "
    'Both sample shapes also take "pictures": null keeps the form\'s picture choices; otherwise give one '
    '{"key":"<key>","source":"...","file":null,"prompt":null} per picture you set, key from reference_pictures: source '
    '"upload" uses a picture the author attached in this conversation, with file its exact file name from '
    'attached_pictures; "generate" has the workshop draw it from the prompt before the video; "model" gives '
    "no picture and lets the video model cast it from the whitebox and the prompt. For a generate picture, prompt is "
    "what the image model is asked to draw (in English, one still: who or what, look, setting, framing); null keeps "
    "the form's (each sample's image_prompts in on_screen). When the author attaches a "
    "photo of their product, a person or a place for this sample, set it as the matching picture. "
    "Never use upload without a file from attached_pictures. "
    "The form changes only through the rules or sample you give in an "
    "answer: never say you changed, ticked or filled something unless this answer carries it."
)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: Words
    # Files the author attached to this message, uploaded to the workshop's own session.
    attachments: list[Annotated[str, StringConstraints(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=MAX_ATTACHMENTS)


class Chat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[Message] = Field(min_length=1, max_length=40)
    step: Step
    sample_id: str | None = Field(default=None, max_length=64)
    # What the form shows right now, saved or not, so the model edits what the author is looking at.
    on_screen: dict | None = None
    # Clips watched earlier in this conversation; their reports are cached, so reading them again is quick.
    seen: list[Clip] = Field(default_factory=list, max_length=3)
    # Audio transcribed earlier in this conversation; the transcription is reused, not paid for again.
    heard: list[Heard] = Field(default_factory=list, max_length=MAX_ATTACHMENTS + 2)


class _Point(assist._Model):
    fact: assist.Line
    limit: assist.Line | None = None
    segment: int | None = Field(default=None, ge=1, le=MAX_SEGMENTS)


class _Speaking(assist._Model):
    from_sec: float = Field(ge=0)
    to_sec: float = Field(gt=0)  # clipped to the segment when filled
    speaker: assist.Short


class _Part(assist._Model):
    motion: str = Field(default="", max_length=2000)
    speaking: list[_Speaking] = Field(default_factory=list, max_length=16)


class _Picture(assist._Model):
    key: str | None = Field(default=None, max_length=64)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    required: bool = False


class _Rules(assist._Model):
    """The whole rules form. A part left null keeps what the form shows."""
    core: assist.Line
    points: list[assist.Line | _Point] = Field(min_length=1, max_length=8)
    directions: list[assist._Pair] | None = Field(default=None, max_length=6)
    industry_examples: list[assist._Pair] | None = Field(default=None, max_length=8)
    pictures: list[_Picture] | None = Field(default=None, max_length=MAX_REFERENCE_IMAGES)
    motion: str | None = Field(default=None, max_length=2000)
    speaking: list[_Speaking] | None = Field(default=None, max_length=16)
    segments: list[_Part] | None = Field(default=None, max_length=MAX_SEGMENTS)


Spoken = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class _SamplePart(assist._Model):
    mapping: dict[str, assist.Line] = Field(default_factory=dict)
    prompt: str = Field(min_length=20, max_length=7000)
    # What the protagonist says, one entry per utterance; empty means nobody speaks.
    lines: list[Spoken] = Field(default_factory=list, max_length=32)


class _SamplePicture(assist._Model):
    key: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    source: Literal["upload", "generate", "model"]
    # The file name of a picture the author attached, for an upload.
    file: Heard | None = None
    # For "generate": what the image model is asked to draw; null keeps the form's prompt.
    prompt: Annotated[str, StringConstraints(max_length=2000)] | None = None


class _Sample(assist._Model):
    """One sample: a single prompt, or one part per segment with what they share."""
    idea: assist.Short
    mapping: dict[str, assist.Line] = Field(default_factory=dict)
    prompt: str | None = Field(default=None, max_length=7000)
    continuity: str = Field(default="", max_length=2000)
    lines: list[Spoken] = Field(default_factory=list, max_length=32)
    segments: list[_SamplePart] | None = Field(default=None, max_length=MAX_SEGMENTS)
    # null keeps the pictures as the form has them.
    pictures: list[_SamplePicture] | None = Field(default=None, max_length=MAX_REFERENCE_IMAGES)


class _Answer(assist._Model):
    reply: Words
    look: list[Clip] = Field(default_factory=list, max_length=3)
    listen: list[Heard] = Field(default_factory=list, max_length=4)
    rules: _Rules | None = None
    sample: _Sample | None = None


def _plain(value):
    """The page's own content, without addresses and storage ids the model has no use for."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()
                if not key.endswith(("_url", "_id", "_ids", "_key", "receipt")) and key != "id" or key == "sample_id"}
    return [_plain(item) for item in value] if isinstance(value, list) else value


def _clips(data: dict, body: Chat) -> dict[str, str]:
    """The clips this draft has, by the asset that holds each."""
    samples = data.get("samples") or {}
    shown = samples.get(body.sample_id) or next((take for take in samples.values() if take.get("asset_id")), {})
    found = {"source": data.get("source_asset_id"), "whitebox": (data.get("whitebox") or {}).get("asset_id"),
             "sample": shown.get("asset_id")}
    return {name: asset for name, asset in found.items() if asset}


async def _watch(ctx, clips: dict[str, str], names: list[str]) -> dict:
    """Reports of the named clips. A clip watched before is answered from its saved report."""
    async def one(name: str):
        try:
            await media._scope(ctx)
            result = await media._analyze(ctx, clips[name], text_only=False)
        except Exception as error:
            log.warning("Workshop chat could not watch %s error=%s", name, type(error).__name__)
            return name, {"unavailable": "这段视频暂时没能看成。"}
        report = result.metadata.get("analysis")
        if result.metadata.get("status") != "completed" or not report:
            return name, {"unavailable": "这段视频暂时没能看成。"}
        try:
            cuts = {"hard_cuts_at_sec": await media.cuts(ctx, clips[name])}
        except Exception as error:
            log.warning("Workshop chat could not find cuts in %s error=%s", name, type(error).__name__)
            cuts = {}
        return name, {**cuts, **{key: report.get(key) for key in ("form", "topic", "hook", "structure", "visual_style",
                                                                    "on_screen_text", "recreate_elements")
                                 if report.get(key)}}
    return dict(await asyncio.gather(*(one(name) for name in dict.fromkeys(names) if name in clips)))


def _source_sentences(data: dict, sentences: list[dict]) -> list[dict]:
    """The original's sentences inside the part the template uses, timed from its start."""
    seconds = workshop.segment_seconds(data)
    starts = workshop.segment_starts(data)
    out = []
    for sentence in sentences:
        middle = (sentence["from_sec"] + sentence["to_sec"]) / 2
        for number, (start, length) in enumerate(zip(starts, seconds, strict=True), start=1):
            if start <= middle < start + length:
                offset = sum(seconds[:number - 1])
                line = {"from_sec": round(sentence["from_sec"] - start + offset, 2),
                        "to_sec": round(min(sentence["to_sec"], start + length) - start + offset, 2),
                        "text": sentence["text"]}
                if len(seconds) > 1:
                    line |= {"segment": number, "segment_from_sec": round(sentence["from_sec"] - start, 2)}
                out.append(line)
                break
    return out


async def _listen(ctx, data: dict, sounds: dict[str, str], names: list[str]) -> dict:
    """What is said in the named clips, from the workshop's own transcription (reused once done)."""
    async def one(name: str):
        try:
            result = await media.transcribe(ctx, sounds[name])
        except Exception as error:
            log.warning("Workshop chat could not transcribe error=%s", type(error).__name__)
            return name, {"unavailable": "这段音频暂时没能转写。"}
        if result["status"] != "completed":
            return name, {"unavailable": "还在转写，请稍后再问。"}
        sentences = [{"from_sec": item["from_sec"], "to_sec": item["to_sec"], "text": item["text"]}
                     for item in result["sentences"]]
        if name == "source":
            sentences = _source_sentences(data, sentences)
            text = "".join(item["text"] for item in sentences)
        else:
            text = result["text"]
        return name, {"text": text[:TEXT_CHARS], "sentences": sentences[:SENTENCES]} if text.strip() else {
            "text": "", "note": "没有人声。"}
    return dict(await asyncio.gather(*(one(name) for name in dict.fromkeys(names) if name in sounds)))


def _segment_material(data: dict, rules: dict) -> dict:
    seconds = workshop.segment_seconds(data)
    if len(seconds) == 1:
        return {}
    return {"segment_seconds": seconds,
            **({"segment_points": {number: _segment_keys(rules, number) for number in range(1, len(seconds) + 1)}}
               if rules.get("skeleton") else {})}


def _material(title, data: dict, body: Chat, clips: dict[str, str], videos: dict, attachments: dict,
              sounds: dict[str, str], heard: dict, images: dict[str, str]) -> dict:
    tax = taxonomy.taxonomy()
    rules = data.get("rules") or {}
    plans = {plan.get("id"): plan for plan in data.get("sample_plans", [])}
    return {
        "step_on_screen": body.step, "current_sample_id": body.sample_id, "on_screen": _plain(body.on_screen),
        "can_watch": list(clips), "videos": videos, "can_listen": list(sounds), "heard": heard,
        **({"use_original_soundtrack": True} if data.get("use_original_soundtrack") else {}),
        "page": {"title": title, **_plain({key: value for key, value in data.items() if key not in _HIDDEN})},
        "duration_sec": data.get("duration_sec"), "aspect_ratio": data.get("aspect_ratio"),
        **_segment_material(data, rules),
        **({"attachments": attachments} if attachments else {}),
        **({"attached_pictures": list(images)} if images else {}),
        "industries": [tax.label(industry) for industry in data.get("industries") or tax.industry_ids()],
        "whitebox_prompt": data.get("whitebox_prompt"), "whitebox_approved": bool((data.get("whitebox") or {}).get("approved")),
        "saved_rules": rules and {
            "motion_description": rules.get("action"), "speaking_windows": rules.get("speech", []),
            "core": rules.get("core"), "points": {item["key"]: item["fact"] for item in rules.get("skeleton", [])},
            "directions": rules.get("directions", []), "industry_examples": rules.get("industry_hints", {}),
            "reference_pictures": {key: {"name": (rules.get("need_names") or {}).get(key, key), "need": need}
                                   for key, need in rules.get("needs", {}).items()},
        },
        "saved_samples": [{
            "id": sample_id, **{key: plan.get(key) for key in ("idea", "prompt", "mapping", "spoken_lines", "no_speech")},
            "result": _plain({key: value for key, value in ((data.get("samples") or {}).get(sample_id) or {}).items()
                              if key in ("status", "approved", "error", "transcript", "dialogue_matches",
                                         "transcription_error", "image_sources", "image_error")}) or None,
        } for sample_id, plan in plans.items()],
    }


def _windows(spoken: list[_Speaking], seconds: float) -> list[dict]:
    return [{"from_sec": item.from_sec, "to_sec": min(item.to_sec, seconds), "speaker": item.speaker}
            for item in spoken if item.from_sec < min(item.to_sec, seconds)]


def _pictures(base: dict, pictures: list[_Picture]) -> tuple[dict, dict]:
    """needs and need_names from the pictures the model listed; a picture already on the form keeps its key."""
    needs, names = base.get("needs") or {}, base.get("need_names") or {}
    by_name = {name: key for key, name in names.items()}
    out_needs, out_names = {}, {}
    taken = set()
    fresh = (f"picture_{index}" for index in range(1, 100) if f"picture_{index}" not in needs)
    for picture in pictures:
        key = picture.key if picture.key in needs and picture.key not in taken else by_name.get(picture.name)
        if key is None or key in taken:
            key = next(fresh)
        taken.add(key)
        out_needs[key] = "required" if picture.required else "optional"
        out_names[key] = picture.name
    return out_needs, out_names


def _filled_rules(base: dict, fill: _Rules, seconds: list[int]) -> dict:
    """The form as the model wrote it, on top of what the form showed."""
    known = {industry.label for industry in taxonomy.taxonomy().industries}
    count = len(seconds)
    # A point the author already had keeps its key, so sample mappings stay attached.
    kept = {item.get("fact"): item for item in base.get("skeleton", []) if item.get("key")}
    used = {item["key"] for item in kept.values()}
    free = (f"k{index}" for index in range(1, 200) if f"k{index}" not in used)
    skeleton = []
    for point in fill.points:
        if isinstance(point, str):  # a bare point keeps whatever note and segment it already had
            skeleton.append(kept.get(point) or {"key": next(free), "fact": point})
            continue
        item = {**(kept.get(point.fact) or {"key": next(free)}), "fact": point.fact}
        item.pop("physical", None), item.pop("segment", None)
        if point.limit:
            item["physical"] = point.limit
        if count > 1 and point.segment and point.segment <= count:
            item["segment"] = point.segment
        skeleton.append(item)
    filled = {**base, "core": fill.core, "skeleton": skeleton}
    if fill.directions is not None:
        filled["directions"] = [pair.model_dump() for pair in fill.directions]
    if fill.industry_examples is not None:
        filled["industry_hints"] = {pair.name: pair.example for pair in fill.industry_examples if pair.name in known}
    if fill.pictures is not None:
        filled["needs"], filled["need_names"] = _pictures(base, fill.pictures)
    if count > 1:
        if fill.segments is not None and len(fill.segments) == count:
            filled["segments"] = [{"action": part.motion.strip(), "speech": _windows(part.speaking, seconds[index])}
                                  for index, part in enumerate(fill.segments)]
    else:
        if fill.motion is not None:
            filled["action"] = fill.motion.strip()
        if fill.speaking is not None:
            filled["speech"] = _windows(fill.speaking, seconds[0])
    return filled


def _segment_keys(rules: dict, number: int) -> list[str]:
    return [item["key"] for item in rules["skeleton"] if item.get("segment") in (None, number)]


def _part(mapping: dict, prompt: str, keys: list[str], spoken: list[str]) -> dict:
    if missing := [key for key in keys if not mapping.get(key)]:
        raise ValueError(f"mapping lacks {missing}")
    # Tagged words in the prompt are the lines; otherwise the lines box carries them and the system tags them later.
    lines = assist.dialogue(prompt) or [line for line in spoken if not any(mark in line for mark in "<>")]
    return {"prompt": prompt, "mapping": {key: mapping[key] for key in keys},
            "spoken_lines": [{"speaker": "hero", "text": line} for line in lines], "no_speech": not lines}


def _filled_sample(rules: dict, fill: _Sample, count: int) -> dict:
    """The sample in the shape the form takes; a segmented template needs one part per segment."""
    if count == 1:
        if not fill.prompt or len(fill.prompt) < 20:
            raise ValueError("prompt missing")
        return {"idea": fill.idea, **_part(fill.mapping, fill.prompt, [item["key"] for item in rules["skeleton"]],
                                            fill.lines)}
    if not fill.segments or len(fill.segments) != count:
        raise ValueError("one part per segment is needed")
    if not fill.continuity.strip():  # the form cannot save a segmented sample without what the parts share
        raise ValueError("continuity missing")
    return {"idea": fill.idea, "continuity": fill.continuity.strip(), "prompt": "", "mapping": {},
            "spoken_lines": [], "no_speech": False,
            "segments": [_part(part.mapping, part.prompt, _segment_keys(rules, number), part.lines)
                         for number, part in enumerate(fill.segments, start=1)]}


def _sample_pictures(rules: dict, pictures: list[_SamplePicture], images: dict[str, str]) -> dict:
    """Plan fields for the pictures the model set; one it cannot place keeps what the form has."""
    out: dict = {}
    extra: dict = {}
    prompts: dict = {}
    for picture in pictures:
        if picture.key not in (rules.get("needs") or {}):
            continue
        asset = images.get(picture.file or "") if picture.source == "upload" else None
        if picture.source == "upload" and not asset:
            continue
        if picture.key in LEGACY_IMAGE_KEYS:
            out |= {f"{picture.key}_mode": picture.source, f"{picture.key}_id": asset}
        else:
            extra[picture.key] = {"mode": picture.source, "asset_id": asset}
        if picture.source == "generate" and picture.prompt and picture.prompt.strip():
            prompts[picture.key] = picture.prompt.strip()
    return out | ({"extra_images": extra} if extra else {}) | ({"image_prompts": prompts} if prompts else {})


def _suggestion(data: dict, body: Chat, answer: _Answer, images: dict[str, str] | None = None) -> dict:
    """The answer's form content, in the shape the form takes; a part that does not fit is left out."""
    out: dict = {}
    saved = data.get("rules")
    try:
        if answer.rules and body.step == "rules":
            shown = body.on_screen if isinstance(body.on_screen, dict) and "skeleton" in body.on_screen else None
            base = {**(saved or {"skeleton": []}), **(shown or {})}
            filled = _filled_rules(base, answer.rules, workshop.segment_seconds(data))
            out["rules"] = workshop._parse(workshop.Rules, filled).model_dump(mode="json")
        if answer.sample and body.step == "samples" and saved:
            out["sample"] = _filled_sample(saved, answer.sample, len(workshop.segment_seconds(data)))
            if answer.sample.pictures:
                out["sample"] |= _sample_pictures(saved, answer.sample.pictures, images or {})
    except Exception as error:  # the reply still stands without the part that did not fit
        log.warning("Workshop chat suggestion dropped error=%s", type(error).__name__)
        out["dropped"] = True
    return out


def _picture(raw: bytes) -> str:
    import base64
    import io

    from PIL import Image, ImageOps

    image = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    image.thumbnail((PICTURE_SIDE, PICTURE_SIDE))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def _document(raw: bytes, mime: str) -> str:
    if mime == "application/pdf":
        import io

        from pypdf import PdfReader

        text = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(raw)).pages[:30])
    else:
        text = raw.decode("utf-8", errors="replace")
    return text[:TEXT_CHARS]


async def _attachments(db, row, ctx, messages: list[dict], wanted: list[str]) -> tuple[dict, dict[str, str]]:
    """Pictures go onto the message that carried them; videos and documents become reports by file name."""
    from assets.service import owned_ready_query
    from core.oss import get_oss
    from db.models.file_asset import FileAsset

    if not wanted:
        return {}, {}, {}
    found = {asset.id: asset for asset in await db.scalars(
        owned_ready_query(row.owner_id, row.workspace_id).where(FileAsset.id.in_(wanted)))}
    if any(asset_id not in found for asset_id in wanted):
        raise workshop._error("附件不存在，或不属于当前工作区，请重新上传。", 422)
    reports: dict = {}
    pictures: dict[str, str] = {}
    videos: dict[str, str] = {}
    labels: dict[str, str] = {}
    for asset_id in wanted:
        asset = found[asset_id]
        name = asset.name or asset_id
        if name in labels.values():  # two files with one name stay apart
            name = f"{name} ({asset_id[-6:]})"
        labels[asset_id] = name
        try:
            if asset.size > 30 * 1024 * 1024 and not asset.mime.startswith("video/"):
                reports[name] = {"unavailable": "文件太大，超过 30MB。"}
            elif asset.mime.startswith("image/"):
                pictures[asset_id] = _picture(await get_oss().get_object(asset.oss_key))
            elif asset.mime.startswith("video/"):
                videos[name] = asset_id
                reports[name] = (await _watch(ctx, {"file": asset_id}, ["file"]))["file"]
            elif asset.mime.startswith("text/") or asset.mime in {"application/pdf", "application/json"}:
                reports[name] = {"text": _document(await get_oss().get_object(asset.oss_key), asset.mime)}
            else:
                reports[name] = {"unavailable": "这种文件暂时读不了，可以换成图片、视频、文本或 PDF。"}
        except Exception as error:  # one unreadable file should not lose the whole reply
            log.warning("Workshop chat could not read attachment error=%s", type(error).__name__)
            reports[name] = {"unavailable": "这个文件没能读取。"}
    for message in messages:
        names = [labels[asset_id] for asset_id in message.get("attachments", [])]
        images = [pictures[asset_id] for asset_id in message.get("attachments", []) if asset_id in pictures]
        if names:
            message["content"] = f"{message['content']}\n[附件：{'、'.join(names)}]"
        if images:
            message["_images"] = images
    return reports, videos, {labels[asset_id]: asset_id for asset_id in pictures}


async def chat(user_id: str, workspace_id: str, draft_id: str, body: Chat) -> dict:
    from light import motion_admissions

    if body.messages[-1].role != "user":
        raise workshop._error("请先说点什么。", 422)
    await taxonomy.refresh()
    async with get_db_session() as db:
        row = await workshop._owned(db, user_id, workspace_id, draft_id)
        motion_admissions.require_open()
        data, title = dict(row.data), row.title
        ctx = await workshop._ctx(db, row)
        messages = [message.model_dump() for message in body.messages]
        wanted = list(dict.fromkeys(asset for message in messages for asset in message["attachments"]))
        if len(wanted) > MAX_ATTACHMENTS:
            raise workshop._error(f"一次对话最多带 {MAX_ATTACHMENTS} 个附件，请清空对话后再传。", 422)
    clips = _clips(data, body)
    try:
        async with asyncio.timeout(LOOK_TIMEOUT_SECONDS):
            async with get_db_session() as db:
                attached, attached_videos, images = await _attachments(db, row, ctx, messages, wanted)
            for message in messages:
                message.pop("attachments", None)
            # The whitebox is silent by design, so only the original, the sample and attached videos are heard.
            sounds = {name: asset for name, asset in clips.items() if name != "whitebox"} | attached_videos
            videos, heard = await asyncio.gather(_watch(ctx, clips, body.seen), _listen(ctx, data, sounds, body.heard))

            def material():
                return _material(title, data, body, clips, videos, attached, sounds, heard, images)

            answer = await assist._ask(ctx, CHAT, material(), _Answer, messages)
            look = [name for name in answer.look if name in clips and name not in videos]
            listen = [name for name in answer.listen if name in sounds and name not in heard]
            if look or listen:
                watched, listened = await asyncio.gather(_watch(ctx, clips, look), _listen(ctx, data, sounds, listen))
                videos, heard = {**videos, **watched}, {**heard, **listened}
                answer = await assist._ask(ctx, CHAT, material(), _Answer, messages)
    except TimeoutError as error:
        raise LightError("MOTION_WORKSHOP_ASSIST", "模型暂时没有返回结果，请重试。", 504) from error
    seen = [name for name, report in videos.items() if "unavailable" not in report]
    listened = [name for name, report in heard.items() if "unavailable" not in report]
    return {"reply": answer.reply, **({"seen": seen} if seen else {}), **({"heard": listened} if listened else {}),
            **_suggestion(data, body, answer, images)}
