#!/usr/bin/env python3
"""Check a spoken-segment prompt before spending anything on it.

Ported from the server-side gate that used to REFUSE a submit. Here it advises:
run it, read what it says, then decide. The rules encode what was measured to
matter for this kind of video — the exact line after 口播台词：, one consistent
visual anchor, an explicit camera design, a stated tone, and "no subtitles" so captions
stay a post step — but a shot that breaks one on purpose is allowed to.

    lint_prompt.py --script "本段台词" --prompt-file seg1.txt --anchor "画面基底"
    lint_prompt.py --broll --prompt-file broll.txt --anchor "画面基底"

--broll drops the rules that only make sense for someone delivering lines.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from typing import Any

#: Punctuation/fillers are inaudible, so they do not count toward the limit.
_PUNCT = re.compile(r"[\s。！？；：，、,.!?;:…·~—\-\"\'“”‘’（）()《》<>【】\[\]]+")
_FILLERS = "嗯呃唔诶哦噢喔呀啊吧呢啦嘛"

#: The spoken line follows this label and ends its line. It used to follow a
#: bare `@`, but the prompt reaches the model verbatim and the model reads the
#: `@` aloud — production STT on 2026-09-14 heard "艾博南宁的姐妹…" for a prompt
#: ending "@南宁的姐妹…" — so no prompt carries an `@` at all.
_DIALOGUE_LABEL = re.compile(
    r"(?:口播台词|spoken line)\s*[:：]\s*(?P<line>[^\n]*)", re.IGNORECASE
)
_NATIVE_DIALOGUE = re.compile(r"<d>\s*\[[A-Za-z][A-Za-z -]*\]\s*((?:[^<>]|<scenetrans>|<cutoff>)+?)\s*</d>")


def normalize_spoken_text(value: str) -> str:
    # NFC + casefold: a Vietnamese or English line heard back as "hôm nay" must equal the
    # written "Hôm nay", and a decomposed diacritic must equal its composed form.
    compact = _PUNCT.sub("", unicodedata.normalize("NFC", value or "")).casefold()
    return compact.translate({ord(char): None for char in _FILLERS})


#: Same measure as plan_shots.py: a Vietnamese syllable is about 1.2 Chinese characters when
#: spoken and an English word about 2, so the 40-character advice is not a letter count.
_LATIN_RUN = re.compile(r"[A-Za-z\u00C0-\u024F\u1E00-\u1EFF]+(?:['’][A-Za-z\u00C0-\u024F\u1E00-\u1EFF]+)*")
_VIETNAMESE = re.compile(r"[ăâđêôơưĂÂĐÊÔƠƯ\u1EA0-\u1EF9]")


def _spoken_units(text: str) -> int:
    words = _LATIN_RUN.findall(text or "")
    if not words:
        return len(normalize_spoken_text(text))
    rest = normalize_spoken_text(_LATIN_RUN.sub("", text))
    return round(len(rest) + (1.2 if _VIETNAMESE.search(text) else 2.0) * len(words))


#: The strong form of the no-text rule: it names text itself, not just
#: subtitles, so the model has no "title" or "watermark" loophole left. Measured
#: 2026-10-15: the weak 无字幕 was ignored on 2 of 5 Seedance 2.0 shots.
_STRONG_NO_TEXT = (
    "不出现任何文字",
    "不要出现任何文字",
    "不得出现任何文字",
    "没有任何文字",
    "no text of any kind",
    "no on-screen text",
)
_POSTER_TEXT_RULE = "保留原画上的已确认宣传文字，不增加字幕、额外文字或水印"


def _first_index(text: str, phrases: tuple[str, ...]) -> int | None:
    folded = text.casefold()
    hits = [folded.find(p.casefold()) for p in phrases]
    hits = [h for h in hits if h >= 0]
    return min(hits) if hits else None


PROMPT_LINT_RULES = {
    "dialogue_exact": {
        "requirement": (
            "Use one native MiniMax H3 dialogue tag per utterance. For other models put "
            "the exact segment dialogue on its own labelled line."
        ),
        "accepted_examples": ["<d>[Chinese] 你好。</d>", "口播台词：<本段逐字台词>", "Spoken line: <exact segment dialogue>"],
    },
    "dialogue_mismatch": {
        "requirement": (
            "Text after 口播台词： should match the segment dialogue; differences are warnings."
        ),
        "accepted_examples": ["口播台词：<本段逐字台词>"],
    },
    "dialogue_at_sign": {
        "requirement": (
            "Keep @ out of the prompt: the model reads it aloud, so it never marks dialogue."
        ),
        "accepted_examples": ["口播台词：<本段逐字台词>"],
    },
    "visual_continuity": {
        "requirement": "Declare the user-confirmed invariants, such as identity; scenes and cameras may vary by shot.",
        "accepted_examples": [
            "全片一致的画面基底：同一人物、服装、场景、光线和产品",
            (
                "Consistent visual base: same presenter, wardrobe, set, lighting, "
                "and product throughout"
            ),
            "Visual anchor: same presenter and setting in every segment",
        ],
    },
    "fixed_camera": {
        "requirement": "Explicitly describe this shot's camera, fixed or moving as the storyboard requires.",
        "accepted_examples": [
            "固定镜头",
            "固定机位",
            "Fixed shot",
            "Fixed camera",
            "Locked-off camera",
            "镜头环绕人物",
            "镜头设计：跟随人物走进门店",
        ],
    },
    "framing": {
        "requirement": "Specify the shot's intended framing; wide shots and close-ups are both valid.",
        "accepted_examples": ["中景", "半身", "近景", "Medium shot", "Half-body", "Close-up"],
    },
    "natural_action": {
        "requirement": "Describe a natural body/hand action for the presenter.",
        "accepted_examples": [
            "自然肢体动作：抬手展示产品",
            "Natural gestures: gently point to the product",
        ],
    },
    "tone": {
        "requirement": "Describe the speaking/performance tone.",
        "accepted_examples": ["语气：专业亲切", "Tone: calm, professional, and friendly"],
    },
    "no_subtitles": {
        "requirement": (
            "For scenes without planned artwork, forbid unwanted text, subtitles, titles and watermarks "
            "and say captions are added only in post. Put it early, right after the visual "
            "base, not after the spoken line. This lowers the odds; it is not proof: "
            "Seedance 2.0 burnt the spoken line into the frame (with 限时 drawn as 随时) on "
            "2026-10-15 although every prompt said 无字幕 twice, so the frames of every "
            "take are still checked before acceptance."
        ),
        "accepted_examples": [
            "画面中不出现任何文字、字幕、标题、水印；字幕只能后期合成。",
            "No text of any kind in the frame — no subtitles, titles or watermarks; "
            "captions are added only in post-production.",
        ],
    },
    "poster_artwork_missing": {
        "requirement": "In a promotional shot, provide the prepared artwork containing the approved copy as a reference image.",
        "accepted_examples": [_POSTER_TEXT_RULE],
    },
    "no_subtitles_weak": {
        "requirement": (
            "A bare 无字幕 is the weak form; prefer the full negative description that "
            "names 文字、字幕、标题、水印 (warning)."
        ),
        "accepted_examples": ["画面中不出现任何文字、字幕、标题、水印；字幕只能后期合成。"],
    },
    "no_subtitles_late": {
        "requirement": (
            "The no-text rule is part of the picture description: place it right after "
            "the visual base, before 口播台词： (warning)."
        ),
        "accepted_examples": [
            "全片一致的画面基底：…\n画面中不出现任何文字、字幕、标题、水印；字幕只能后期合成。\n…\n口播台词：…",
        ],
    },
    "unsafe_asset_reference": {
        "requirement": (
            "Do not put URLs or asset IDs in prompt text; use numbered reference labels."
        ),
        "accepted_examples": ["参考图片1", "参考视频1"],
    },
    "invalid_image_reference": {
        "requirement": (
            "Every numbered image reference must exist in this segment's supplied assets."
        ),
        "accepted_examples": ["参考图片1"],
    },
    "invalid_video_reference": {
        "requirement": (
            "Every numbered video reference must exist in this segment's supplied assets."
        ),
        "accepted_examples": ["参考视频1"],
    },
    "invalid_asset": {
        "requirement": "Every input_assets entry must be a ready image/video owned by this user.",
        "accepted_examples": ["Remove the invalid id or replace it with a ready owned asset id"],
    },
    "dialogue_too_long": {
        "requirement": (
            "Prefer at most 40 normalized spoken characters; the selected model's live "
            "duration limit, not this linter, is authoritative."
        ),
        "accepted_examples": ["Split this dialogue into two contiguous segments"],
    },
    "generated_output_as_reference": {
        "requirement": (
            "Reference the originally uploaded material, not a previously generated "
            "segment output of this production."
        ),
        "accepted_examples": ["Use the original upload's asset id as the reference"],
    },
}


def contains_any(value: str, phrases: tuple[str, ...]) -> bool:
    lowered = value.casefold()
    return any(phrase.casefold() in lowered for phrase in phrases)


def lint_issue(code: str, message: str) -> dict:
    rule = PROMPT_LINT_RULES.get(code, {})
    return {"code": code, "message": message,
            "requirement": rule.get("requirement", message),
            "accepted_examples": rule.get("accepted_examples", [])}


def lint_prompt(
    *,
    script_text: str,
    prompt: str,
    visual_anchor: str,
    image_count: int,
    video_count: int,
    speech: bool = True,
) -> dict:
    """Lint one segment's prompt.

    ``speech=False`` (a b-roll shot) drops the rules that only make sense for
    a person delivering lines — exact dialogue, framing of that person, their
    gestures and tone. What stays is what holds for any shot in the film:
    visual continuity, no burned-in subtitles, no `@` for the model to read
    aloud, and honest asset references.
    """
    failures: list[str] = []
    issues: list[dict] = []
    warnings: list[str] = []

    def fail(code: str, message: str) -> None:
        failures.append(message)
        issues.append(lint_issue(code, message))

    if "@" in prompt:
        fail(
            "dialogue_at_sign",
            "prompt 不能出现 @，模型会把它念成“艾特”",
        )
    if speech:
        spoken_length = _spoken_units(script_text)
        if spoken_length > 40:
            warnings.append(f"台词 {spoken_length} 字，建议压到 40 字以内")
        labelled = _DIALOGUE_LABEL.search(prompt)
        if "<d>" in prompt or "</d>" in prompt:
            native = _NATIVE_DIALOGUE.findall(prompt)
            words = re.sub(r"<(?:scenetrans|cutoff)>", "", " ".join(native))
            if labelled or len(native) != prompt.count("<d>") or len(native) != prompt.count("</d>"):
                fail("dialogue_exact", "H3 每次发言只用一个完整的 <d>[Language] 原句</d> 标签")
            elif normalize_spoken_text(words) != normalize_spoken_text(script_text):
                fail("dialogue_mismatch", "H3 对白或顺序与本段逐字台词不一致")
        elif labelled is None:
            fail("dialogue_exact", "请标记逐字台词，H3 用 <d>[Language] 原句</d>，其他模型用「口播台词：」")
        elif normalize_spoken_text(labelled.group("line")) != normalize_spoken_text(script_text):
            warnings.append("[dialogue_mismatch] 口播台词后的台词与台词字段不一致")
    elif "<d>" in prompt or "</d>" in prompt:
        fail("dialogue_exact", "无对白镜头的提示词不能包含 H3 对白标签")

    anchor = visual_anchor.strip()
    anchor_is_literal = bool(anchor) and anchor.casefold() in prompt.casefold()
    anchor_is_declared = contains_any(
        prompt,
        (
            "全片一致的画面基底",
            "全片一致画面基底",
            "画面一致性",
            "一致的视觉基底",
            "consistent visual base",
            "consistent visual anchor",
            "visual anchor",
        ),
    )
    if not (anchor_is_literal or anchor_is_declared):
        fail("visual_continuity", "prompt 缺少全片一致的画面基底")
    if speech and not contains_any(
        prompt,
        (
            "固定镜头",
            "固定机位",
            "锁定镜头",
            "镜头跟随",
            "fixed shot",
            "fixed camera",
            "locked-off camera",
            "locked off camera",
            "static camera",
            "tracking shot",
            "camera follows",
            "镜头环绕",
            "环绕镜头",
            "镜头推进",
            "镜头拉远",
            "镜头后拉",
            "镜头平移",
            "orbit",
            "dolly",
            "pan shot",
            "push in",
            "pull back",
        ),
    ) and not re.search(r"(?:镜头设计|camera design)\s*[:：]\s*\S+", prompt, re.IGNORECASE):
        fail("fixed_camera", "prompt 必须说明本段镜头设计，固定或运动按已确认分镜选择")
    if speech and not contains_any(
        prompt,
        (
            "中景",
            "半身",
            "近景",
            "中近景",
            "medium shot",
            "half-body",
            "half body",
            "close-up",
            "close up",
            "medium close-up",
            "全景",
            "远景",
            "特写",
            "wide shot",
            "long shot",
            "extreme close-up",
        ),
    ):
        fail("framing", "prompt 缺少本段景别或构图")
    if speech and not contains_any(
        prompt,
        (
            "自然肢体动作",
            "自然动作",
            "手势",
            "姿态",
            "微笑",
            "点头",
            "前倾",
            "抬手",
            "举起",
            "拿起",
            "转动",
            "托住",
            "放回",
            "指向",
            "走动",
            "走进",
            "推门",
            "转身",
            "walking",
            "natural gesture",
            "natural movement",
            "hand gesture",
            "point to",
            "point toward",
            "gently lift",
            "gently hold",
        ),
    ):
        fail("natural_action", "prompt 缺少自然肢体动作")
    if speech and not contains_any(
        prompt,
        ("语气", "口播语气", "tone", "delivery", "speaking style", "performance style"),
    ):
        fail("tone", "prompt 缺少语气描述")
    no_text_phrases = (
        "不出现任何文字",
        "不要出现任何文字",
        "不得出现任何文字",
        "没有任何文字",
        "不出现文字",
        "无字幕",
        "不要字幕",
        "不显示字幕",
        "no text of any kind",
        "no on-screen text",
        "no text",
        "no subtitles",
        "without subtitles",
        "subtitles: none",
        "captions: none",
    )
    poster_rule_at = _first_index(prompt, (_POSTER_TEXT_RULE,))
    no_text_at = _first_index(prompt, no_text_phrases)
    if poster_rule_at is not None and not image_count:
        fail("poster_artwork_missing", "保留宣传文字需要已制作的原画作为参考图片")
    if no_text_at is None and poster_rule_at is None:
        fail(
            "no_subtitles",
            "prompt 必须写明画面中不出现任何文字、字幕、标题、水印，字幕只能后期合成",
        )
    elif no_text_at is not None:
        if not contains_any(prompt, _STRONG_NO_TEXT):
            warnings.append(
                "[no_subtitles_weak] 只写了“无字幕”：建议改为“画面中不出现任何文字、字幕、"
                "标题、水印；字幕只能后期合成”——生成端仍可能把台词画进画面，抽帧检查不能省"
            )
        label_at = _first_index(prompt, ("口播台词", "spoken line", "<d>"))
        if label_at is not None and no_text_at > label_at:
            warnings.append(
                "[no_subtitles_late] 无文字要求写在台词之后：建议紧跟画面基底、放在口播台词之前"
            )
    if re.search(r"https?://|asset://|asset[_-][A-Za-z0-9]", prompt, re.IGNORECASE):
        fail(
            "unsafe_asset_reference",
            "prompt 正文不得包含 URL 或素材 ID，只能用参考图片N/参考视频N",
        )
    for value in re.findall(r"参考图片(\d+)", prompt):
        if int(value) < 1 or int(value) > image_count:
            fail(
                "invalid_image_reference",
                f"prompt 引用了不存在的参考图片{value}（实际 {image_count} 张）",
            )
    for value in re.findall(r"参考视频(\d+)", prompt):
        if int(value) < 1 or int(value) > video_count:
            fail(
                "invalid_video_reference",
                f"prompt 引用了不存在的参考视频{value}（实际 {video_count} 个）",
            )
    return {"ok": not failures, "failures": failures, "issues": issues, "warnings": warnings}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--script", default="")
    parser.add_argument("--anchor", required=True, help="The shared visual base, verbatim.")
    parser.add_argument("--images", type=int, default=0)
    parser.add_argument("--videos", type=int, default=0)
    parser.add_argument("--broll", action="store_true", help="A shot with nobody speaking.")
    parser.add_argument("--rules", action="store_true", help="Print the rule book and exit.")
    args = parser.parse_args()

    if args.rules:
        print(json.dumps(PROMPT_LINT_RULES, ensure_ascii=False, indent=2))
        return 0

    prompt = open(args.prompt_file, encoding="utf-8").read()
    report = lint_prompt(
        script_text=args.script,
        prompt=prompt,
        visual_anchor=args.anchor,
        image_count=args.images,
        video_count=args.videos,
        speech=not args.broll,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    # Advice, not a gate: a non-zero code would turn "look at this" into
    # "stop", which is the behaviour this skill exists to get away from.
    return 0


if __name__ == "__main__":
    sys.exit(main())
