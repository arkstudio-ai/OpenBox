"""Review and save a reusable recipe from a finished work."""

from db.base import get_db_session
from light import media_templates, media_video_spec
from light.media_templates import Draft
from light.mode import LightError
from question.cards import CardKind, CardOption, ask_card, register
from tool.tool import ToolContext, ToolResult, define_tool

KIND = "media_template_save"
SAVE_LABEL = "确认并保存私有草稿"
REVIEW_LABEL = "仅确认制作说明"
REMAKE_LABEL = "保存为自有素材复刻模板"
REPLACE_LABEL = "保存为原片局部替换模板"


async def _apply(db, session, row, payload, option):
    choice = (option or {}).get("id")
    if choice == "review":
        return {"title": "制作说明已确认", "output": "用户仅确认了制作说明。模板未保存。",
                "metadata": {"saved": False}}
    if choice not in {"save", "save_remake", "save_replace"}:
        return {"title": "模板待调整", "output": "用户跳过了保存或选择调整。模板未保存。",
                "metadata": {"saved": False}}
    try:
        if session.user_id != row.user_id or session.workspace_id != payload["workspace_id"]:
            raise media_templates.missing()
        async with db.begin_nested():
            candidate = Draft.model_validate(payload["draft"])
            if choice == "save_remake" and candidate.video_spec is not None:
                spec = media_video_spec.as_remake(candidate.video_spec.model_dump())
                candidate = candidate.model_copy(update={"video_spec": media_video_spec.VideoSpec.model_validate(spec)})
            draft = await media_templates.save_draft(
                db, row.user_id, session.workspace_id, session.id, candidate,
            )
    except LightError as exc:
        return {"title": "模板未保存", "output": str(exc),
                "metadata": {"saved": False, "blocked": True, "code": exc.code}}
    url = f"/app/skills?section=media&tab=mine&template={draft['id']}"
    return {
        "title": "模板草稿已保存",
        "output": f"已保存《{draft['title']}》v{draft['version']}。"
                  f"请打开[我的模板]({url})在精简版试做、确认成品并提交。"
                  f"修订此模板时将 revises_edition_id 设为 {draft['id']}。",
        "metadata": {"saved": True, "edition_id": draft["id"], "version": draft["version"], "url": url},
    }


register(CardKind(KIND, "保存模板草稿", _apply, voice_answerable=False, present="inline"))


async def execute(args: Draft, ctx: ToolContext) -> ToolResult:
    if not all((ctx.user_id, ctx.workspace_id, ctx.session_id, ctx.message_id, ctx.part_id)):
        return ToolResult(title="无法确认模板", output="请在已登录的专业版对话中确认模板。")
    try:
        async with get_db_session() as db:
            source = await media_templates._pro_source(db, ctx.user_id, ctx.workspace_id, ctx.session_id,
                                                       args.asset_id, args.entry_id)
            details = ""
            if args.entry_id == "video":
                from light.media_video_spec import VideoSpec, label, resolve
                spec = await resolve(db, source, args.recipe, args.video_spec, require_source=True)
                facts = label(spec)
                if not spec["duration_sec"]:
                    raise LightError("MEDIA_TEMPLATE_DURATION_MISSING", "请先确认成片总时长，再提交模板说明。", 422)
                args = args.model_copy(update={"video_spec": VideoSpec.model_validate(
                    {key: spec[key] for key in VideoSpec.model_fields if key in spec}
                )})
                mode = "可选择用自己的素材复刻，或在完整原片上局部替换" if spec["mode"] == "replace" else "用自己的素材按分镜复刻"
                details = f"\n\n{mode} · 按所选成片：{facts}（以下时间优先于拍摄说明中的旧时间）"
                if spec["shot_spans"]:
                    details += "\n分镜（秒）：" + "、".join(f"{a:g}–{b:g}" for a, b in spec["shot_spans"])
                if spec.get("section_ends"):
                    details += "\n各剧情段的末镜：" + "、".join(map(str, spec["section_ends"]))
                if spec["replacement_shots"] is not None:
                    details += "\n可替换镜号：" + "、".join(map(str, spec["replacement_shots"]))
                if spec.get("requires_original_audio"):
                    details += "\n选择原片局部替换时，需要带原声的完整原片。"
                if spec["replaceable"]:
                    details += "\n可替换：" + spec["replaceable"]
    except LightError as exc:
        return ToolResult(title="模板未保存", output=str(exc), metadata={"blocked": True, "code": exc.code})
    save_options = [CardOption("save", SAVE_LABEL, "保存后可以在「我的模板」里试做。")]
    if args.video_spec is not None and args.entry_id == "video" and args.video_spec.mode == "replace":
        save_options = [
            CardOption("save_remake", REMAKE_LABEL, "用每次提供的图片或视频重拍，沿用已确认的剧情、台词和分镜。", recommended=True),
            CardOption("save_replace", REPLACE_LABEL, "每次提供完整原视频，直接剪用其中保留的片段。"),
        ]
    await ask_card(
        ctx, kind=KIND, header="确认模板制作说明",
        question=f"《{args.title}》\n\n{args.recipe}{details}\n\n请选择是否保存到「我的模板」。",
        options=[
            *save_options,
            CardOption("review", REVIEW_LABEL, "确认当前说明，稍后可以再保存。"),
            CardOption("revise", "需要调整制作说明", role="cancel"),
        ],
        payload={"workspace_id": ctx.workspace_id, "draft": args.model_dump(mode="json")},
        display={"purpose": "review"},
        requires_confirmation=True,
    )


media_template_tool = define_tool(
    "media_template",
    description=(
        "Show the draft to the owner and let them explicitly choose whether to save it as a private media template. "
        "Supports video, footage_edit, menu and poster. Read the media-template-author skill first and call this tool "
        "to review the complete recipe instead of using a generic question. Use the real source asset attached to this "
        "professional conversation. For a revision pass revises_edition_id. The card saves the confirmed draft itself. "
        "Report success only when it returns an edition_id. It cannot run a trial, submit a review or publish."
    ),
    parameters=Draft, execute=execute, sandbox_required=False, parallel_safe=False,
)
