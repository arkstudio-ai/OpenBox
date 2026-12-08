"""星海智算 MiniMax H3 V2, https://docs.jusuanhub.com/docs/models/video/h3-v2."""

from collections import Counter
import re
from urllib.parse import quote, urlsplit

from video.providers.router import VideoRequestError

MODEL = "JusuanHub-MiniMax-H3"
#: 秘塔 (metaso.cn/api/minimax) resells the same H3 V2 endpoints, so it is
#: declared on this channel with its own provider. Measured 2026-12-08: 768P
#: 9:16 text and first+last-frame takes are accepted with `optimizePrompt`,
#: return a native audio track, and deliver from files.metaso.cn.
METASO_MODEL = "Metaso-MiniMax-H3"
MODELS = frozenset({MODEL, METASO_MODEL})
SUBMIT_PATH = "/v2/video_generation"
RESOLUTIONS = ("544p", "768p", "1080p")
RATIOS = {"21:9", "16:9", "4:3", "1:1", "3:4", "9:16"}
FRAME_ROLES = {"first_frame", "last_frame"}
SIZE_LIMITS_MIB = {"first_frame": 16, "last_frame": 16, "reference_image": 30,
                   "reference_video": 50, "reference_audio": 15}


MAX_IMAGES = 9
MAX_VIDEOS = 1
MAX_AUDIO = 3
MAX_INPUTS = 12
MAX_PROMPT = 7000
DURATION = (5, 15)
MAX_TOTAL_MIB = 128


def model_guidance() -> str:
    sizes = ", ".join(f"{role}={limit}" for role, limit in SIZE_LIMITS_MIB.items())
    return ("first_frame plus optional last_frame OR visual/audio references; no mixing; "
            f"image<={MAX_IMAGES} ({MAX_IMAGES - 1} with video), video<={MAX_VIDEOS}, audio<={MAX_AUDIO}, total<={MAX_INPUTS}; "
            f"audio requires a visual reference; prompt<={MAX_PROMPT}; native audio and no watermark; load minimax-h3 for prompt format; "
            f"file limits in MiB: {sizes}; combined<={MAX_TOTAL_MIB} MiB")


def validate(*, resolution, ratio, duration, generate_audio, watermark, input_mimes,
             roles, prompt):
    if resolution not in RESOLUTIONS or ratio not in RATIOS or not DURATION[0] <= duration <= DURATION[1]:
        raise VideoRequestError("星海云 H3 V2 支持 544p、768p、1080p，固定画幅和 5–15 秒时长。")
    if watermark or not generate_audio:
        raise VideoRequestError("星海云 H3 V2 生成带原生音轨的无水印视频，暂不支持静音或水印开关。")
    if prompt is not None and (not prompt.strip() or len(prompt) > MAX_PROMPT):
        raise VideoRequestError(f"星海云 H3 提示词需要 1–{MAX_PROMPT} 个字符。")
    if len(roles) != len(input_mimes):
        raise VideoRequestError("每份星海云 H3 参考素材都需要指定角色。")
    counts = Counter(roles)
    for role, mime in zip(roles, input_mimes, strict=True):
        kind = "image" if role in FRAME_ROLES else role.removeprefix("reference_")
        if role not in SIZE_LIMITS_MIB or not mime.startswith(kind + "/"):
            raise VideoRequestError("星海云 H3 的参考角色与素材类型不匹配。")
    if FRAME_ROLES & counts.keys():
        if counts.keys() - FRAME_ROLES or counts["first_frame"] != 1 or counts["last_frame"] > 1:
            raise VideoRequestError("星海云 H3 首尾帧模式需要一张首帧和至多一张尾帧，不能混用全能参考。")
    elif (counts["reference_video"] > MAX_VIDEOS or counts["reference_audio"] > MAX_AUDIO
          or counts["reference_image"] > MAX_IMAGES - counts["reference_video"] or len(roles) > MAX_INPUTS):
        raise VideoRequestError(f"星海云 H3 全能参考最多 {MAX_VIDEOS} 段视频、{MAX_AUDIO} 段音频和 {MAX_INPUTS} 份素材。图片最多 {MAX_IMAGES} 张，有视频时最多 {MAX_IMAGES - 1} 张。")
    elif counts["reference_audio"] and not (counts["reference_image"] or counts["reference_video"]):
        raise VideoRequestError("星海云 H3 的参考音频需要搭配参考图或参考视频。")


def validate_sizes(inputs, roles):
    sizes = [row.size for row in inputs]
    if any(not 0 < size <= SIZE_LIMITS_MIB[role] * 1024**2
           for size, role in zip(sizes, roles, strict=True)) or sum(sizes) > MAX_TOTAL_MIB * 1024**2:
        raise VideoRequestError("参考素材超出星海云 H3 的单文件大小限制或 128 MiB 总大小限制。")


def build_payload(*, prompt, refs, resolution, ratio, duration, generate_audio, watermark):
    roles = tuple(ref["role"] for ref in refs)
    validate(resolution=resolution, ratio=ratio, duration=duration, generate_audio=generate_audio,
             watermark=watermark, input_mimes=[ref["kind"] + "/unknown" for ref in refs],
             roles=roles, prompt=prompt)
    content = [{"type": "text", "text": prompt}]
    for ref in refs:
        url = urlsplit(ref["url"])
        if (url.scheme != "https" or not url.hostname or url.port not in (None, 443)
                or url.username is not None or url.fragment):
            raise VideoRequestError("星海云 H3 需要可公开读取的 HTTPS 参考素材地址。")
        kind = ref["kind"] + "_url"
        content.append({"type": kind, "role": ref["role"], kind: {"url": ref["url"]}})
    return SUBMIT_PATH, {
        "model": "MiniMax-H3", "resolution": resolution.upper(), "ratio": ratio,
        "duration": duration, "optimizePrompt": False, "content": content,
    }


def query_path(task_id):
    return "/v2/query/video_generation/" + quote(task_id, safe="")


def query_task(raw, task_id):
    task = raw.get("task") if isinstance(raw, dict) else None
    if not isinstance(task, dict) or task.get("id") != task_id or not task.get("status"):
        raise RuntimeError("星海云返回了无效的视频任务查询结果。")
    return task


def result_url(task, base_url):
    content = task.get("content")
    url = content.get("url") if isinstance(content, dict) else None
    if not isinstance(url, str):
        return ""
    address, host = urlsplit(url), urlsplit(base_url).hostname or ""
    # A reseller may serve the file from a subdomain of its API host.
    if (address.scheme != "https" or address.port not in (None, 443) or address.username is not None
            or not (address.hostname == host or (address.hostname or "").endswith("." + host))):
        raise VideoRequestError("星海云返回了无效的视频下载地址。")
    return url


def failure_detail(task):
    error = task.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, str) and re.fullmatch(r"[a-z0-9_-]{1,64}", code):
        return f"星海云视频生成失败（{code}）。"
    return "星海云视频生成未完成。"
