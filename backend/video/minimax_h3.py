"""Prompt guidance and native dialogue shared by the OpenBox MiniMax H3 routes."""
import json
import re
import unicodedata
from pathlib import Path

from core.markdown import parse_frontmatter
from tool.video_providers import VideoRequestError

SKILL = "minimax-h3"
LEGACY_SKILL = "comfyui-h3"
DIRECTORY = Path(__file__).resolve().parents[1] / ".openbox" / "skills" / SKILL
CHANNELS = {"JusuanHub-MiniMax-H3": "cloud", "Metaso-MiniMax-H3": "cloud", "ComfyUI-MiniMax-H3": "comfyui"}
_DIALOGUE = re.compile(r"<d>\s*\[[A-Za-z][A-Za-z -]*\]\s*((?:[^<>]|<scenetrans>|<cutoff>)+?)\s*</d>")
_BOUNDARY = re.compile(r"<(?:scenetrans|cutoff)>")
_OLD_LANGUAGE = re.compile(r'(^\s*|\bintegrated_multimodal_description:\s*)Language of all visible copy and any spoken lines: ("(?:[^"\\]|\\.)*")\.[ \t]*')
_OLD_LABEL = re.compile(r"(?:^[ \t]*|(?<=[。！？.!?；;，, \t]))(?:口播台词|spoken line)[ \t]*[:：][ \t]*([^<>\n]*)$", re.I | re.M)


def reference(name: str) -> str:
    return (DIRECTORY / "references" / (name + ".md")).read_text(encoding="utf-8")


def guidance(model: str | None) -> str:
    channel = CHANNELS.get(model)
    if not channel:
        return ""
    _, body = parse_frontmatter((DIRECTORY / "SKILL.md").read_text(encoding="utf-8"))
    return "\n".join((f'<skill_content name="{SKILL}" channel="{channel}">', body,
                      reference("prompt-writing"), reference(channel), "</skill_content>"))


def dialogue(prompt: str) -> list[str]:
    lines = [_BOUNDARY.sub("", match[1]).strip() for match in _DIALOGUE.finditer(prompt)]
    if prompt.count("<d>") != len(lines) or prompt.count("</d>") != len(lines) or not all(lines):
        raise VideoRequestError("请将原生台词写为 <d>[Chinese] 台词</d>，每次发言单独标记。")
    return lines


def _words(value: str, *, ignore_case: bool = True) -> str:
    normalized = unicodedata.normalize("NFC", value)
    if ignore_case:
        normalized = normalized.casefold()
    return "".join(c for c in normalized
                   if not c.isspace() and not unicodedata.category(c).startswith("P"))


def _utterance(line: str, language: str) -> str:
    from light.video_language import for_text, language_code

    languages = {"zh": "Chinese", "en": "English", "vi": "Vietnamese", "th": "Thai"}
    tag = languages.get(language_code(language))
    if not tag and re.fullmatch(r"[A-Za-z][A-Za-z -]*", language):
        tag = language
    if not tag and not language:
        tag = languages.get(for_text(line, "en" if re.search(r"[A-Za-z]", line) else None))
    if not tag or any(c in line for c in "<>"):
        raise VideoRequestError("请用 <d>[Language] 原句</d> 标明本镜对白及实际语言。")
    return f"<d>[{tag}] {line}</d>"


def _insert_dialogue(prompt: str, speech: str) -> str:
    scene, separator, sound = prompt.partition("overall_soundscape:")
    return f"{scene.rstrip()}\n{speech}\n{separator}{sound}".strip()


def _tag_legacy_line(prompt: str, line: str, language: str) -> str:
    """Upgrade the earlier cloud tool's approved line without repeating it."""
    utterance = _utterance(line, language)
    if _words(line) in _words(prompt):
        # Only replace a clearly identified utterance. Text on signs and
        # labels can intentionally share words with the approved dialogue.
        speech = re.compile(r"(?:说|问|答|喊|念|\b(?:says?|asks?|replies|speaks?)\b)"
                            r"(?:[^。！？.!?\n<>]{0,28}?[「“\"'：:]\s*|\s+)"
                            + re.escape(line), re.I)
        matches = list(speech.finditer(prompt))
        if len(matches) == 1:
            end = matches[0].end()
            return prompt[:end - len(line)] + utterance + prompt[end:]
        if _words(prompt) == _words(line):
            return utterance
        raise VideoRequestError("对白已出现在镜头描述中，请在实际发声处用 <d>[Language] 原句</d> 标记一次。")
    return _insert_dialogue(prompt, f"(S1) says {utterance}")


def tag_workshop_dialogue(prompt: str, lines: list[str]) -> str:
    """Add the author's ordered script to a prompt that has no native tags."""
    # The script fields own the actual words. Remove former structured speech
    # labels so that the general H3 preparation does not treat them as overrides.
    prompt = _OLD_LABEL.sub("", prompt)
    speech = ["Only the protagonist speaks. Speak only the tagged lines below, in order."]
    speech.extend(f"(S1) says {_utterance(line, '')}" for line in lines)
    return _insert_dialogue(prompt, "\n".join(speech))


def prepare_dialogue(prompt: str, line: str, *, no_speech: bool, generate_audio: bool,
                     language: str = "", legacy_cloud: bool = False) -> tuple[str, str | None]:
    header = _OLD_LANGUAGE.search(prompt)
    if header:
        language = language or json.loads(header[2])
        prompt = prompt[:header.start()] + header[1] + prompt[header.end():]
    labels = [m for m in _OLD_LABEL.finditer(prompt)
              if prompt.rfind("<d>", 0, m.start()) <= prompt.rfind("</d>", 0, m.start())]
    for label in reversed(labels):
        value = label[1].strip()
        if not value or (line and _words(line) != _words(value)):
            raise VideoRequestError("旧口播台词与核准原句不一致，请核对后提交。")
        line = line or value
        prompt = prompt[:label.start()] + prompt[label.end():]
    if labels:
        prompt = prompt.strip()
    lines = dialogue(prompt)
    if not lines and line and (legacy_cloud or labels):
        prompt = _tag_legacy_line(prompt, line, language)
        lines = dialogue(prompt)
    if lines:
        if no_speech or not generate_audio or "@" in prompt:
            raise VideoRequestError("H3 原生对白需启用音频，不能标为无台词，也不能包含 @。")
        expected = " ".join(lines)
        if line and _words(line) != _words(expected):
            raise VideoRequestError("spoken_line 必须与 H3 <d> 标签中的对白和顺序一致。")
        return prompt, expected
    if line or not no_speech:
        raise VideoRequestError("使用 <d>[Chinese] 台词</d> 写原生对白，或明确设置 no_speech=true。")
    return prompt, None
