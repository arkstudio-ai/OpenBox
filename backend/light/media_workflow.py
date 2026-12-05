"""Trace a selected final cut to its own inputs. Only the portable graph is pinned in the buyer's session."""

from collections import defaultdict
import hashlib
import json
import re
from urllib.parse import unquote, urlsplit

from sqlalchemy import JSON, select, type_coerce

from assets.service import owned_ready_query
from core.oss import OssNotConfigured, get_oss
from db.models.file_asset import FileAsset
from db.models.image_gen_cache import ImageGenCache
from db.models.message import Message
from db.models.part import Part
from db.models.video_job import VideoJob
from light.mode import LightError
from project.workspace import CACHE_ROOT
from video.ims_catalog import KNOWN_FILTERS, KNOWN_TRANSITIONS
from video.timeline import Timeline

ROLES = {"first_frame", "last_frame", "reference_image", "reference_video", "reference_audio"}


async def capture(db, source, *, shot_spans=()):
    """Local step numbers are stable under replay and carry no owner identifiers."""
    steps, evidence, seen, sessions = {}, {}, {}, {}
    incomplete = False
    owned = owned_ready_query(source.user_id, source.workspace_id)
    try:
        oss = get_oss()
    except OssNotConfigured:
        oss = None

    assets = {source.id: source}

    async def asset_for(ref):
        if not isinstance(ref, str):
            return None
        if ref in assets:
            return assets[ref]
        try:
            parts = urlsplit(ref) if "://" in ref else None
        except ValueError:
            return None
        if parts:
            if not oss or not ((parts.scheme == "oss" and parts.netloc == getattr(oss, "bucket", None))
                               or (parts.scheme == "https" and parts.netloc in
                                   {getattr(oss, "host", None), getattr(oss, "internal_host", None)})):
                return None
            condition = FileAsset.oss_key == unquote(parts.path.lstrip("/"))
        elif ref.startswith(f"{CACHE_ROOT}/assets/"):
            asset_id, separator, filename = ref.removeprefix(f"{CACHE_ROOT}/assets/").partition("/")
            if not separator or "/" in filename:
                return None
            condition = (FileAsset.id == asset_id) & (FileAsset.name == filename)
        else:
            condition = FileAsset.id == ref.removeprefix("asset:")
        assets[ref] = await db.scalar(owned.where(condition).limit(1))
        return assets[ref]

    async def image_call(asset):
        row = (await db.execute(select(ImageGenCache.request_data, ImageGenCache.model).where(
            ImageGenCache.asset_id == asset.id, ImageGenCache.user_id == source.user_id,
        ).order_by(ImageGenCache.created_at.desc()).limit(1))).first()
        if row and isinstance(row.request_data, dict) and "input_asset_ids" in row.request_data:
            return row.request_data, {**row.request_data, "model": row.model}
        # Historic tool records have two encodings. Match an explicitly returned output,
        # never the last image call or a similar filename in the chat.
        if asset.session_id not in sessions:
            calls = defaultdict(list)
            data = type_coerce(Part.data, JSON)
            records = await db.scalars(select(Part.data).join(Message, Message.id == Part.message_id).where(
                Part.session_id == asset.session_id, Part.user_id == source.user_id, Message.role == "assistant",
                Part.type == "tool", data["tool"].as_string() == "image_gen"))
            for record in records:
                state = record.get("state") or record
                if not isinstance(state, dict) or state.get("status") != "completed":
                    continue
                meta = state.get("metadata") or record.get("metadata") or {}
                args = state.get("input") or record.get("input") or {}
                if not isinstance(meta, dict) or not isinstance(args, dict) or meta.get("error"):
                    continue
                keys = meta.get("asset_ids") or [meta.get("asset_id")]
                for key in keys if isinstance(keys, list) else []:
                    if isinstance(key, str):
                        calls[key].append((args, meta))
            sessions[asset.session_id] = calls
        matches = sessions[asset.session_id].get(asset.id, [])
        return matches[0] if len(matches) == 1 else None

    async def visit(asset, window=None, path=()):
        nonlocal incomplete
        if asset is None or asset.id in path or len(path) >= 32:
            incomplete = True
            return None
        reusable = seen.get((asset.id, None))
        if reusable and steps[reusable]["op"] in {"material", "video_generate", "image_generate"}:
            return reusable
        key = (asset.id, window)
        if key in seen:
            return seen[key]
        if len(steps) >= 512:
            incomplete = True
            return None
        tag = f"s{len(steps) + 1}"
        seen[key] = tag
        node = steps[tag] = {"op": "untraced", "media": asset.mime.partition("/")[0]}
        record = evidence[tag] = {"asset_id": asset.id, "asset_name": asset.name, "recorded_at": asset.created_at.isoformat()}
        path = (*path, asset.id)

        async def link(ref, bounds=None):
            return await visit(await asset_for(ref), bounds, path)

        if asset.source != "agent":
            seen[(asset.id, None)] = tag
            node["op"] = "material"
            if asset.description:
                record["material_description"] = asset.description
            return tag
        if node["media"] == "image":
            # The shot editor materializes actual frames under a deterministic asset id.
            # Verify that identity before reading the input id out of a filename.
            if asset.id.startswith("asset_remake_"):
                from light.remake import _reference_id
                key = asset.name.removesuffix(".jpg")
                frame = re.fullmatch(r"shot-frame-(asset_[A-Za-z0-9_-]+)-(first_frame|last_frame)", key)
                resize = re.fullmatch(r"shot-input-(asset_[A-Za-z0-9_-]+)-(\d+)x(\d+)(-padded)?", key)
                if (frame or resize) and _reference_id(asset, key) == asset.id:
                    if resize:
                        node.update(op="resize_image", input=await link(resize[1]), width=int(resize[2]),
                                    height=int(resize[3]), preserve_edges=bool(resize[4]))
                    else:
                        video = await asset_for(frame[1])
                        meta = (video.meta or {}) if video else {}
                        duration = meta.get("duration_sec")
                        if frame[2] == "first_frame" or isinstance(duration, (int, float)) and duration > 0:
                            at = 0 if frame[2] == "first_frame" else max(0, duration - 1 / (meta.get("fps") or 25))
                            node.update(op="extract_frame", position=frame[2],
                                        input=await visit(video, (at, at + 0.001), path))
                    return tag
            call = await image_call(asset)
            if call:
                args, meta = call
                refs = meta.get("input_asset_ids", args.get("input_images") or [])
                seen[(asset.id, None)] = tag
                node.update(op="image_generate", inputs=[await link(x) for x in refs])
                if mask := meta.get("mask_asset_id") or args.get("mask_image"):
                    node["mask"] = await link(mask)
                record.update(prompt=args.get("prompt"), model=meta.get("model"))
            return tag
        job = await db.scalar(select(VideoJob).where(
            VideoJob.output_asset_id == asset.id, VideoJob.user_id == source.user_id,
            VideoJob.session_id == asset.session_id, VideoJob.status == "completed",
            VideoJob.kind.in_(("compose", "render", "segment")),
        ).order_by(VideoJob.completed_at.desc(), VideoJob.id.desc()).limit(1))
        if job is None:
            return tag
        record.update(job_id=job.id, model=job.model, recorded_at=job.created_at.isoformat())
        request = job.request_data or {}
        if job.kind == "segment":
            seen[(asset.id, None)] = tag
            node["op"] = "video_generate"
            record["prompt"] = job.prompt
            roles, ids = request.get("roles"), request.get("input_asset_ids")
            if (isinstance(roles, list) and isinstance(ids, list) and len(roles) == len(ids)
                    and all(isinstance(role, str) and role in ROLES for role in roles)):
                node["inputs"] = [{"role": role, "step": await link(ref)} for role, ref in zip(roles, ids)]
            ratio = request.get("ratio")
            if isinstance(ratio, str) and re.fullmatch(r"adaptive|[0-9]{1,5}:[0-9]{1,5}", ratio):
                node["generation_ratio"] = ratio
            for field in ("duration", "generate_audio", "no_speech"):
                if isinstance(request.get(field), (int, float, bool)):
                    node[field] = request[field]
            return tag
        try:
            timeline = Timeline.model_validate(request.get("timeline"))
        except ValueError:
            return tag
        node.update(op="compose", shots=[])
        if timeline.filter in KNOWN_FILTERS:
            node["filter"] = timeline.filter
        for shot, span in zip(timeline.shots, timeline.shot_spans()):
            cut = shot.model_dump(exclude={"asset", "filter"}, exclude_defaults=True, mode="json")
            if shot.filter in KNOWN_FILTERS:
                cut["filter"] = shot.filter
            if shot.transition_out and shot.transition_out.type not in KNOWN_TRANSITIONS:
                cut["transition_out"].pop("type", None)
            bounds = None
            if span:
                start, end = span
                if window:
                    start, end = max(start, window[0]), min(end, window[1])
                if start >= end:
                    continue
                cut["span"] = [start, end]
                source_in = round(shot.in_sec + (start - span[0]) * shot.speed, 4)
                length = round((end - start) * shot.speed, 4)
                cut.update(in_sec=source_in, duration_sec=length)
                bounds = (source_in, round(source_in + length, 4))
            elif window:
                # A historic open-ended edit cannot prove which nested shots survived this trim.
                node["unresolved_trim"] = True
                continue
            node["shots"].append({**cut, "step": await link(shot.asset, bounds)})
        for track in ("audio", "overlays", "captions", "texts"):
            clips = []
            for clip in getattr(timeline, track):
                if window and (clip.from_sec >= window[1] or (clip.to_sec is not None and clip.to_sec <= window[0])):
                    continue
                info = {key: val for key, val in clip.model_dump(mode="json").items()
                        if key in {"from_sec", "to_sec", "in_sec", "x", "y", "width", "height", "opacity",
                                   "volume", "speed", "fade_in_sec", "fade_out_sec", "duck_under_captions"}}
                copy = getattr(clip, "text", None) or getattr(getattr(clip, "voiceover", None), "text", None)
                if copy:
                    record.setdefault("source_copy", []).append({"track": track, "from_sec": clip.from_sec,
                                                                 "to_sec": clip.to_sec, "text": copy})
                if ref := getattr(clip, "asset", None):
                    start = max(clip.from_sec, window[0]) if window else clip.from_sec
                    end = clip.to_sec if not window else min(clip.to_sec or window[1], window[1])
                    offset = clip.in_sec + start - clip.from_sec
                    bounds = (offset, offset + end - start) if end is not None else None
                    info.update(from_sec=start, to_sec=end, in_sec=round(offset, 4))
                    info["step"] = await link(ref, bounds)
                if getattr(clip, "voiceover", None):
                    info["voiceover"] = True
                if getattr(clip, "library_id", None):
                    info["library_music"] = True
                clips.append(info)
            if clips:
                node[track] = clips
        return tag

    root = await visit(source)
    partial = incomplete or any(node["op"] == "untraced" or node.get("unresolved_trim") or
                                (node["op"] == "video_generate" and "inputs" not in node) or
                                (node["op"] in {"video_generate", "image_generate"} and not evidence[tag].get("prompt"))
                                for tag, node in steps.items())
    spans = shot_spans or [cut["span"] for cut in steps[root].get("shots", []) if "span" in cut]
    shot_steps = _shot_steps(steps, root, spans)
    if shot_spans and steps[root]["op"] == "compose":
        edit_end = max((cut["span"][1] for cut in steps[root]["shots"] if "span" in cut), default=0)
        if abs(edit_end - shot_spans[-1][1]) > 0.15:
            shot_steps = [[] for _ in shot_spans]
    return {"version": 1, "root": root, "steps": steps, "evidence": evidence,
            "partial": partial or any(not shot for shot in shot_steps),
            "production_order": _production_order(steps, evidence), "shot_steps": shot_steps}


def _production_order(steps, evidence):
    """Dependencies precede consumers, even if the final cut used takes out of filming order."""
    ordered = []
    seen = set()

    def add(tag):
        if tag is None or tag in seen:
            return
        seen.add(tag)
        node = steps[tag]
        for key in ("input", "mask"):
            add(node.get(key))
        for key in ("inputs", "shots", "audio", "overlays"):
            for item in node.get(key, []):
                add(item.get("step") if isinstance(item, dict) else item)
        ordered.append(tag)

    for tag in sorted(steps, key=lambda key: evidence[key]["recorded_at"]):
        add(tag)
    return ordered


def _shot_steps(steps, root, spans):
    """Resolve final camera shots through trims, nested compositions and speed ramps."""
    def sources(tag, start, end):
        node = steps.get(tag, {})
        if node.get("op") != "compose":
            return [tag] if tag else []
        result = []
        for cut in node["shots"]:
            if "span" not in cut:
                continue
            left, right = cut["span"]
            lo, hi = max(left, start), min(right, end)
            if hi - lo < 0.0001:
                continue
            source_in, speed = cut.get("in_sec", 0), cut.get("speed", 1)
            result.extend(sources(cut["step"], source_in + (lo - left) * speed, source_in + (hi - left) * speed))
        return result

    shots = []
    for index, (start, end) in enumerate(spans):
        # Exclude the parts of a dissolve shared with the adjacent camera shots.
        lo = max(start, spans[index - 1][1]) if index else start
        hi = min(end, spans[index + 1][0]) if index + 1 < len(spans) else end
        if hi <= lo:
            lo, hi = start, end
        # Edit-list boundaries can fall between two encoded frames.
        margin = min(0.05, (hi - lo) / 3)
        shots.append(list(dict.fromkeys(sources(root, lo + margin, hi - margin))))
    return shots


def signature(workflow):
    raw = json.dumps(workflow, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def bind_prompts(workflow, prompts):
    needed = {tag for tag, record in workflow["evidence"].items() if record.get("prompt") or record.get("source_copy")}
    if prompts is not None:
        missing = needed.difference(prompts)
        if missing or prompts.keys() - workflow["steps"].keys():
            message = "请用成片记录中的步骤号填写提示词。"
            if missing:
                message += "仍需填写：" + "、".join(sorted(missing)) + "。"
            message += "可用步骤号：" + "、".join(workflow["steps"]) + "。"
            raise LightError("MEDIA_TEMPLATE_WORKFLOW_CHANGED", message, 409)
    for tag, prompt in (prompts or {}).items():
        workflow["steps"][tag]["direction"] = prompt
    return needed


def portable(workflow):
    keys = ("version", "root", "steps", "partial", "shot_steps", "production_order")
    return {k: workflow[k] for k in keys if k in workflow} if workflow else None


def inputs_for_shot(workflow, shot):
    """Enforce input roles only when a cut has one identifiable generation step."""
    if not workflow:
        return None
    steps = workflow["steps"]
    root = steps[workflow["root"]]
    if shots := workflow.get("shot_steps"):
        if not any(len(tags) == 1 and "inputs" in steps[tags[0]]
                   and steps[tags[0]]["op"] == "video_generate" for tags in shots):
            return None
        if len(shots) == 1:
            shot = 1
        if not isinstance(shot, int) or not 1 <= shot <= len(shots):
            raise ValueError(f"Select the original cut number in shot (1–{len(shots)}).")
        sources = shots[shot - 1]
        if len(sources) == 1 and steps[sources[0]]["op"] == "video_generate":
            return steps[sources[0]].get("inputs")
        return None
    if root["op"] == "compose":
        nodes = [steps.get(cut.get("step"), {}) for cut in root["shots"]]
        if root.get("unresolved_trim") or not nodes or any(n.get("op") != "video_generate" for n in nodes):
            return None
    elif root["op"] == "video_generate":
        nodes = [root]
    else:
        return None
    if len(nodes) == 1:
        shot = 1  # Long adaptations may split this same source shot into multiple requests.
    if not any("inputs" in node for node in nodes):
        return None
    if not isinstance(shot, int) or not 1 <= shot <= len(nodes):
        raise ValueError(f"Select the original cut number in shot (1–{len(nodes)}).")
    return nodes[shot - 1].get("inputs")
