"""A self-contained change to the current finished cut. Other advanced chat keeps its history."""
from __future__ import annotations

import json
import re

from agent.extensions import ReadScope, set_plugin_state
from agent.tools.catalogue_sources import StepWorkflow
from core.config import agent_tuning_enabled
from core.log import create_logger
from light.production_outputs import current_result, edit_map
from light.video_language import render_output_language
from models.message import TextPart
from video.tools import set_production_output_language

log = create_logger("light.finecut")
_HISTORY_REFERENCE = re.compile(
    r"(?:之前|刚才|前面|刚刚).{0,5}(?:说|聊|讨论|约定|提过)|(?:按|用|参考)之前|上次|上文|上一版|"
    r"(?:我|你)说的|按.{0,6}(?:讨论|商量)|聊天记录|(?:我|此前|前面|刚才|之前).{0,8}(?:上传|发过|发的|选过)|"
    r"\b(?:earlier|previous|as discussed|last time|you suggested)\b|lần trước|đã bàn", re.I,
)
_SHOT = re.compile(r"第\s*[\d一二三四五六七八九十]+\s*(?:个)?(?:镜|段|条字幕)|\b(?:shot|caption)\s*#?\d+|cảnh\s*\d+|字幕", re.I)
_TRIM = re.compile(r"裁剪|剪短|剪掉|剪去|剪辑|延长|缩短|提前|延后|延迟|静音|设为|调低|调高|调整|改[到为]|删[掉除]|"
                   r"\b(?:trim|cut|shorten|extend|shift|move|remove|mute|unmute|set)\b|cắt|rút ngắn|kéo dài|tắt tiếng", re.I)
_EDL = re.compile(r"video_compose.{0,30}(?:submit|validate)|\"shot_trims\"|完整时间线.{0,30}(?:提交|剪辑)", re.I)
_MUSIC = re.compile(r"(?:删除|移除|去掉|去除|取消|关掉|静音)(?:所有|原有|背景)?(?:配乐|音乐)|(?:背景音乐|配乐)静音|"
                    r"\b(?:remove|mute) (?:the )?(?:background )?music\b|bỏ nhạc nền", re.I)
_NEW_WORK = re.compile(
    r"重拍|重新生成|新生成|发布到|上传到|替换人物|新增镜头|"
    r"(?:做|制作|生成|画|设计|写|创建|导出)(?:一[张个份条段幅篇]|个|张)?(?:新的?)?"
    r"(?:海报|图片|插画|视频|文案|邮件|广告|配音|歌曲)|"
    r"\b(?:regenerate|reshoot|publish|upload)\b|"
    r"\b(?:make|create|design|write|generate)\s+(?:(?:me|a|an|new|another)\s+)*(?:poster|image|video|email|song)\b|"
    r"(?:tạo|làm|thiết kế)\s+(?:một\s+)?(?:poster|video|ảnh)", re.I,
)
_NEGATED = re.compile(r"(?:不要|不得|不用|无需|不必|禁止|不再|不|don’t|don't|do not|without)\s*(?:再次|再)?\s*$", re.I)
# A second, independent instruction must itself fit the editing scope.
_ADDITIONAL = re.compile(r"(?:另外|顺便|然后|并且|并帮我|再帮我|还要|同时(?:请|帮我))|\b(?:and then|and|also)\b|\bvà\b", re.I)
_EDIT_CONTINUATION = re.compile(r"交付|等待|提交|保留|保持|对齐|剪辑|不(?:要|用)|deliver|preserve|wait", re.I)
_DISCUSSION = re.compile(r"吗[？?]?$|如何|是否|为什么|有什么建议|解释|是什么意思|建议怎么|"
                         r"\b(?:how (?:would|does|should)|can you explain|what if|do you recommend)\b", re.I)


def _standalone(message):
    if getattr(message, "role", None) != "user":
        return False
    parts = message.parts
    if not parts or any(not isinstance(part, TextPart) or part.origin != "human" or part.synthetic
                        or part.ignored or part.origin_ref.get("entrypoint") != "session_prompt" for part in parts):
        return False
    text = "\n".join(part.text for part in parts)
    if _DISCUSSION.search(text) or any(not _NEGATED.search(text[:m.start()]) for m in _NEW_WORK.finditer(text)):
        return False
    if any(not (_SHOT.search(clause) and _TRIM.search(clause) or _MUSIC.search(clause)
                or _EDIT_CONTINUATION.search(clause)) for clause in _ADDITIONAL.split(text)[1:]):
        return False
    return not _HISTORY_REFERENCE.search(text) and bool(
        _EDL.search(text) or _MUSIC.search(text) or (_SHOT.search(text) and _TRIM.search(text))
    )


class FineCutTurn(StepWorkflow):
    read_scope = ReadScope(history=False, reason="finished_cut")
    initial_tool_ids = frozenset({"video_compose", "capability_search"})
    # Inspecting the existing cut, transcript or music is a discoverable operation.
    eligible = initial_tool_ids | {"footage_analyze", "video_analyze", "video_transcribe", "music_search"}

    def __init__(self, session, source_turn_id, job_id, facts):
        self.language = render_output_language(session)
        self.source_turn_id = source_turn_id
        self.job_id = job_id
        self.data = json.dumps(facts, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    async def for_message(cls, session, message):
        if (getattr(session, "kind", "normal") != "normal" or session.light_entry not in {"video", "footage_edit"}
                or not _standalone(message) or not agent_tuning_enabled("light_finecut", session.workspace_id)):
            return None
        try:
            output, job = await current_result(session)
            if not output or job is None or job.kind != "compose":
                return None
            timeline = (job.request_data or {}).get("timeline") or {}
            shots = timeline.get("shots") or []
            captions = timeline.get("captions") or []
            if not 0 < len(shots) <= 60 or len(captions) > 200:
                return None
            form = session.light_production
            cuts = edit_map(timeline, form)
            if not cuts:
                return None
            for cut, source in zip(cuts, shots):
                cut.update(in_sec=source.get("in_sec", 0), duration_sec=source.get("duration_sec"))
            facts = {"name": output["name"], "asset_id": output["id"], "canvas": timeline.get("canvas"),
                     "shots": cuts, "captions": [{"caption": n, **{k: c[k] for k in ("text", "from_sec", "to_sec")}}
                                                 for n, c in enumerate(captions, 1)],
                     "script": form.get("script", "")}
            # An unusual production with a very large script or cut map keeps the ordinary projection intact.
            if len(json.dumps(facts, ensure_ascii=False)) > 20000:
                return None
            return cls(session, message.id, job.id, facts)
        except Exception as exc:
            log.warning("Current cut could not be resolved; retaining conversation history (%s)", type(exc).__name__)
            return None

    def tools(self, tools, *, for_prompt=False):
        return {name: tool for name, tool in tools.items() if tool.id in self.eligible}

    def bind_context(self, ctx):
        set_production_output_language(ctx, self.language)
        set_plugin_state(ctx, "video.edit_parent", self.job_id)

    async def prompt(self, *, language, **kwargs):
        from light.prompt import output_language_line
        instructions = (
            "Edit the current finished composition using the owner's request. The JSON is reference data. "
            "Use video_compose with the existing timeline and one-based shot/caption numbers. "
            'A local trim has timeline={"shot_trims":[{"shot":3,"in_sec":1.8}]}; '
            "shot_trims[].volume sets native sound for that shot, caption_times moves subtitles, remove_music removes the backing track. "
            "Specify only requested changes. The current master is bound automatically. Preserve other tracks, "
            "cuts and duration unless requested. Wait for delivery via video_compose action=await_ready. "
            "Use capability_search if an additional media inspection tool is needed."
        )
        return output_language_line(language) + "\n" + instructions, [self.data]
