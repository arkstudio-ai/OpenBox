"""Choose generated speech from the brief, independent of the interface locale."""

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Literal

from babel import Locale
from babel.core import get_global, parse_locale
from babel.numbers import get_territory_currencies

from core.markdown import parse_frontmatter
from core.ui_language import LANGS, speech_language

Language = Literal["zh", "en", "vi"]
NAMES = {"zh": "普通话", "en": "English", "vi": "Tiếng Việt (Vietnamese)"}
LOCALES = {"zh": "zh-CN", "en": "en-US", "vi": "vi-VN", "th": "th-TH"}
END_CARD = {"zh": "片尾", "en": "End card", "vi": "Thẻ kết"}
MEDIA_TAGS = {"zh": "zho", "en": "eng", "vi": "vie"}

_OUTPUT_LANGUAGE = re.compile(
    r"(?:用|使用|输出|说|配音为|字幕用)\s*(越南语|英语|英文|普通话|中文)"
    r"|(越南语|英语|英文|普通话|中文)(?:的)?(?:对白|字幕|成片|视频|旁白)"
    r"|(?:\bin\s+|\bbằng\s+|\bdùng\s+)(vietnamese|tiếng việt|tieng viet|english|tiếng anh|tieng anh|mandarin|chinese|tiếng trung|tieng trung)\b",
    re.I,
)
_DECLARED = {
    "越南语": "vi", "越文": "vi", "vietnamese": "vi", "tiếng việt": "vi", "tieng viet": "vi",
    "英语": "en", "英文": "en", "english": "en", "tiếng anh": "en", "tieng anh": "en",
    "普通话": "zh", "中文": "zh", "简体中文": "zh", "mandarin": "zh", "chinese": "zh", "tiếng trung": "zh", "tieng trung": "zh",
}
_THAI_NAMES = {"泰语", "泰文", "ภาษาไทย", "ไทย", "thai", "tiếng thái", "tieng thai"}
_VIETNAMESE = re.compile(r"[Ạ-ỹĐđĂăƠơƯư]|\b(?:tiếng việt|tieng viet)\b", re.I)
_VI_PLAIN = re.compile(r"\b(?:tao video|lam video|quang cao|phu de|loi thoai|loi dan|cua hang|mon an|cho toi)\b", re.I)
_HAN = re.compile(r"[\u3400-\u9fff]")
_ENGLISH = re.compile(r"\b(?:the|and|you|with|this|make|for|please|my|i|is)\b", re.I)


@lru_cache(maxsize=1)
def _localization_skill() -> str:
    path = Path(__file__).with_name("skills") / "production-language" / "SKILL.md"
    _, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    return body.strip()


@lru_cache(maxsize=1)
def _market_language_names() -> dict[str, str]:
    return {name.casefold(): code for tag in LANGS
            for code, name in Locale.parse(tag, sep="-").languages.items()}


def _market_territory(output_language: str) -> str | None:
    label = unicodedata.normalize("NFKC", output_language).strip().casefold()
    try:
        code, territory, *_ = parse_locale(label.replace("_", "-"), sep="-")
    except ValueError:
        code, territory = None, None
    if territory:
        return territory
    if named_locale := _market_language_names().get(label):
        code, territory, *_ = parse_locale(named_locale)
        if territory:
            return territory
    code = language_code(label) or code
    likely = get_global("likely_subtags").get(code)
    return parse_locale(likely)[1] if likely else None


def localization_guidance(entry: str, output_language: str) -> str:
    territory = _market_territory(output_language)
    fallback = ""
    if territory and (currencies := get_territory_currencies(territory)):
        country = Locale("en").territories.get(territory, territory)
        fallback = (
            f"Default audience market: {country} ({territory}). Local currency: {', '.join(currencies)}. "
            "Apply this default when the owner has not specified a market for this version. "
            "Use the currency information only when the current brief calls for a price.\n"
        )
    return f"Production type: {entry}. Apply the corresponding rules below.\n{fallback}{_localization_skill()}\n"


def _requested(text: str) -> Language | None:
    match = _OUTPUT_LANGUAGE.search(unicodedata.normalize("NFC", text))
    return _DECLARED[next(group.lower() for group in match.groups() if group)] if match else None


def for_text(text: str, fallback: str | None = None) -> Language | None:
    text = unicodedata.normalize("NFC", text)
    if _VIETNAMESE.search(text) or _VI_PLAIN.search(text):
        return "vi"
    if _HAN.search(text):
        return "zh"
    if len(_ENGLISH.findall(text)) >= 2:
        return "en"
    return fallback if fallback in NAMES else None


def output_name(form: dict, app_language: str | None) -> str:
    """An empty override follows the resolved App locale at submission."""
    return (form.get("output_language") or "").strip() or NAMES[speech_language(app_language)]


def render_output_language(session) -> str:
    """Keep the submitted language for later edits in the same video conversation."""
    if getattr(session, "light_entry", None) != "video":
        return ""
    run = (getattr(session, "light_production", None) or {}).get("run") or {}
    return (run.get("output_language") or "") if run.get("action") == "render" else ""


def language_code(name: str) -> str | None:
    normalized = unicodedata.normalize("NFKC", name).strip().casefold()
    if normalized in _DECLARED:
        return _DECLARED[normalized]
    if normalized in _THAI_NAMES:
        return "th"
    for code, locale in LOCALES.items():
        if normalized in {NAMES.get(code, code).casefold(), code, locale.casefold()}:
            return code
    return None


def recognition_hint(name: str) -> str:
    """Only send existing explicit ASR hints to the configured transcriber."""
    code = language_code(name)
    return code if code in NAMES else "auto"


def task_output_name(form: dict, app_language: str | None = None) -> str:
    run = form.get("run") or {}
    return (run.get("output_language") if app_language is None or run.get("revision") == form.get("revision")
            else None) or output_name(form, app_language)


def footage_direction(form: dict, app_language: str | None = None) -> str:
    return (
        "本次剪辑的产出语言取自以下 JSON 的 language 字段。Agent 回复、新写的文案、画面文字、字幕和补录旁白均使用此语言。"
        "保留品牌名、用户明确要求原样保留的文字，并按用户选择保留原声。字幕翻译应忠于原话；不改动原始录音。\n"
        + json.dumps({"language": task_output_name(form, app_language)}, ensure_ascii=False)
    )


def task_direction(form: dict, app_language: str | None = None) -> str:
    return (
        "本任务的产出语言取自以下 JSON 的 language 字段，该字段仅为语种或地区变体名称。"
        "Agent 回复、分镜、片名、字幕、画面文字和片尾，以及所有新生成的对白、口播和旁白均使用此语言。"
        "保留品牌名和用户明确要求原样保留的文字。把参考脚本中的对白翻译为自然口语，"
        "每个相关镜头的生成提示明确声明发音语言，写入实际目标语台词和 spoken_line，"
        "字幕使用目标语言字形和重音。模板、素材、界面默认语言或历史草稿不能改变本任务选择。"
        "工具无法产生目标语配音时说明原因，不能改用另一种语言交付。\n"
        + json.dumps({"language": task_output_name(form, app_language)}, ensure_ascii=False)
    )


def for_form(form: dict, lang: str | None) -> Language | None:
    if "output_language" in form:
        # The older structured planners only accept these three codes. Their
        # callers use the requested text language when a code is unavailable.
        code = language_code(output_name(form, lang))
        return code if code in NAMES else None
    copy = form.get("reference_copy")
    if not copy and not form.get("remake_adaptation"):
        copy = form.get("script")
    promotion = form.get("promotion_brief") or {}
    inputs = [text for text in (copy, form.get("brief"), *promotion.values()) if text]
    if requested := next((value for text in inputs if (value := _requested(text))), None):
        return requested
    default = speech_language(lang)
    return default if default == "vi" else for_text("\n".join(inputs), default)


def speech_hint(language: Language | None, line: str) -> str:
    if not line:
        return ""
    return f"只用 {NAMES[for_text(line, language) or 'zh']} 清楚地说指定台词。"


def direction(language: Language) -> str:
    return (
        f"本次成片语言是{NAMES[language]}。用户可见的分镜说明、镜头标题、对白、字幕、旁白、片名和片尾文案使用此语言。"
        "保留品牌名和业主指定的逐字台词，模板示例和界面语言不改变成片语言。"
    )
