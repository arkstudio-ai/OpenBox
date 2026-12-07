"""What the agent is told when the person is in Light mode (4bb0d546:docs/LIGHT_MODE_PLAN.md §4.4).

One stable fragment per session: it names the entry and its steps, so every
``question`` card can carry a ``step_id`` the App lights up, and it asks for the
one-decision-per-card manner the guided page is built around. Stable text keeps
the provider prompt cache warm across turns.
"""
from __future__ import annotations

from core.ui_language import DEFAULT as DEFAULT_LANG, stored_ui_language, ui_language_for
from light.entries import light_entries
from light.examples import examples_fragment
from light.mode import ui_mode

#: The step the ``example_pick`` card lights (tool/example_pick.py ``STEP_ID``).
EXAMPLE_STEP = "example"

LIGHT_MODE_TEXT = (
    "界面模式：Light（功能引导）。这个人是第一次用 AI 工作台的小店老板。规则："
    "每张卡只问一件事，能点选就用 question 的选项，不让对方打字；"
    "需要确认时只出一张合并的 review 卡（内容、时长、素材一起），不要拆成多张；"
    "不出现模型名、档位的内部名称、积分/秒或任何技术词；价格由界面按整条显示，你不要估算积分；"
    "工具过程不解释，直接给结果；对方插话先回答，再回到当前步骤。"
)


#: How the interface language is named to the model, and what it must use for everything the person sees.
LANGUAGE_NAMES = {"zh-CN": "中文", "en-US": "英文（English）", "vi-VN": "越南语（Tiếng Việt）"}


def output_language_line(lang: str | None) -> str:
    """One line per fragment (4bb0d546:docs/LIGHT_MODE_I18N_PLAN.md §2.4): replies, card titles and options, on-screen text."""
    name = LANGUAGE_NAMES.get(lang or DEFAULT_LANG, LANGUAGE_NAMES[DEFAULT_LANG])
    line = (
        f"默认对用户的所有输出（回复、卡片、文案、菜单、海报、成片标题、字幕及新生成的对白和旁白）用{name}。"
        "技能说明和示例的语言不会改变输出语言。保留原声、店名和用户要求逐字使用的文字；"
        "用户明确要求另一种或多种输出语言时，按其要求或所选多语模板制作。"
    )
    return line + ("越南语可保留英文专有名词。" if lang == "vi-VN" else "")


def _added_scenes(entry_id: str) -> list:
    """Scenes the content team added in the console; the skill's own list does not know them."""
    from light.taxonomy import base, taxonomy
    shipped = set(base().scene_ids(entry_id))
    entry = taxonomy().entry(entry_id)
    return [scene for scene in (entry.scenes if entry else []) if scene.id not in shipped]


def entry_fragment(entry_id: str | None, lang: str | None = None, *, reference_parts: list[str] | None = None,
                   interactive: bool = True) -> str:
    """The entry named in the interface language, so step labels and the title match what the person sees."""
    entry = light_entries(lang).entry(entry_id or "") if entry_id else None
    if entry is None:
        return ""
    steps = " → ".join(f"{step.id}({step.label})" for step in entry.steps
                       if interactive or step.id != EXAMPLE_STEP)
    lines = [
        f"专题页：{entry.title}（entry_id={entry.id}），对应技能 `{entry.skill}`，开始前先读取它。",
        f"步骤条：{steps}。每次调用 question 都填 step_id（取其中一个 id），界面据此点亮步骤。",
        "开场卡已经发出，对方的第一句话是对它的回答；开场卡里点选的样子就是这次的风格，不要再问一遍。",
    ]
    if interactive and EXAMPLE_STEP in entry.step_ids():
        lines.append("步骤条里的 example（挑样例）不用你发 question：类型一确定就调用一次 example_pick，"
                     "样例卡由它发出并等对方选；选中的那条会在工具结果里给你，这次就照它做。"
                     "工具列表里暂时没有 example_pick 时，先调用 capability_search（names 填 example_pick）取到它，"
                     "下一步再调用，不要因此跳过这一步。")
        added = _added_scenes(entry.id)
        if added:
            references = reference_parts if reference_parts is not None else lines
            references.append("这个入口的类型除了技能里列的，运营还加了：" + "、".join(f"{s.label}（scene={s.id}）" for s in added)
                         + "。对方说的用途更像其中一个时，example_pick 的 scene 就填它的 id。")
    return " ".join(lines)


async def shop_fragment(user_id: str | None, workspace_id: str | None = None) -> str:
    """The shop name and what it leads with, from `stores`, when the owner has told us."""
    if not user_id or not workspace_id:
        return ""
    try:
        from store.service import get_store
        store = await get_store(workspace_id, user_id)
    except Exception:
        return ""
    if store is None:
        return ""
    name = " ".join(str(store.get("name") or "").split())[:40]
    headline = " ".join(str(store.get("headline") or "").split())[:40]
    if not name and not headline:
        return ""
    bits = [f"店名「{name}」" if name else "", f"主打「{headline}」" if headline else ""]
    return "这家店：" + "，".join(bit for bit in bits if bit) + "（老板告诉我们的；没说换主题时，视频默认拍这个主打）。"


async def light_mode_fragment(user_id: str | None, session, *, lang: str | None = None, look_context=None,
                              step_parts: list[str] | None = None) -> str:
    """Empty for ordinary chats; the Light rules (and the entry's steps) for guided ones.

    The provider path supplies ``step_parts`` for reference data on the current input:
    when a list is passed, a guided production's form, selected example and
    current result, which change as the form is saved and results arrive,
    are appended to it as one fragment instead of being returned; the
    returned instructions carry the language and the rules for the guided entry.
    """
    if session is None or getattr(session, "kind", "normal") != "normal":
        return ""
    entry_id = getattr(session, "light_entry", None)
    mode = await ui_mode(user_id) if user_id else "pro"
    if mode != "light" and not entry_id:
        return ""
    lang = lang or await ui_language_for(user_id)
    if getattr(session, "light_production", None):
        from light.examples import production_fragment
        from light.production_form import IMAGE_ENTRIES, artwork_instruction, production_instructions, prompt_data
        from light.production_outputs import current_result_context
        result_context = await current_result_context(session)
        reference = await production_fragment(session, look_context=look_context)
        from light import video_language
        guided = ["Current form: " + prompt_data(session.light_production), reference, result_context]
        if session.light_entry == "video":
            language = video_language.TASK_OUTPUT_LANGUAGE
            guided.insert(0, video_language.task_language_data(session.light_production, lang))
        # The output language is form data the owner or the model can type freely.
        # Like the video entry, keep only fixed directions here and pass the
        # name with the step's input, never in the system role.
        elif session.light_entry == "footage_edit" and "output_language" in session.light_production:
            language = video_language.FOOTAGE_OUTPUT_LANGUAGE
            guided.insert(0, video_language.task_language_data(session.light_production, lang))
        elif session.light_entry in IMAGE_ENTRIES and "output_language" in session.light_production:
            language = artwork_instruction(session.light_entry, session.light_production, lang,
                                           language_in_step=True)
            guided.insert(0, video_language.task_language_data(session.light_production, lang))
        else:
            language = output_language_line(lang)
        instructions = language + "\n" + production_instructions(session)
        if step_parts is not None:
            step_parts.append("\n".join(filter(None, guided)))
            return instructions
        return "\n".join(filter(None, [instructions, *guided]))
    parts = [LIGHT_MODE_TEXT, output_language_line(lang)]
    from light.example_gate import can_answer_card
    fragment = entry_fragment(entry_id, lang, reference_parts=step_parts,
                              interactive=bool(entry_id and can_answer_card(session)))
    if fragment:
        parts.append(fragment)
    shop = await shop_fragment(user_id, getattr(session, "workspace_id", None))
    references = step_parts if step_parts is not None else parts
    if shop:
        references.append(shop)
    references.extend(filter(None, [await examples_fragment(user_id, session)]))  # 参考样例 (light/examples.py)
    return "\n".join(parts)


# --- the personal assistant's view of Light (4bb0d546:docs/LIGHT_MODE_IMPL_PLAN.md §11) -----------------------

#: App route of a home entry's topic page (``Paths.lightTopic``).
TOPIC_PATH = "/light/topic/{entry_id}"
AVAILABILITY_LABELS = {
    "ok": {"zh-CN": "可用", "en-US": "Available", "vi-VN": "Dùng được"},
    "needs_desktop": {"zh-CN": "需要云电脑", "en-US": "Needs a cloud desktop", "vi-VN": "Cần máy tính đám mây"},
    "needs_plan": {"zh-CN": "需要套餐", "en-US": "Needs a plan", "vi-VN": "Cần gói dịch vụ"},
    "coming_soon": {"zh-CN": "即将上线", "en-US": "Coming soon", "vi-VN": "Sắp ra mắt"},
    "needs_binding": {"zh-CN": "需要绑定{platform}", "en-US": "Needs {platform} linked", "vi-VN": "Cần liên kết {platform}"},
}
BINDING_NAMES = {"douyin": {"zh-CN": "抖音", "en-US": "Douyin", "vi-VN": "Douyin"}}


def availability_label(availability: str, binding: str | None = None, lang: str | None = None) -> str:
    lang = lang if lang in LANGUAGE_NAMES else DEFAULT_LANG
    labels = AVAILABILITY_LABELS.get(availability)
    if labels is None:
        return availability
    if availability == "needs_binding":
        platform = binding or "douyin"
        return labels[lang].format(platform=BINDING_NAMES.get(platform, {}).get(lang, platform))
    return labels[lang]


async def entries_directory(user_id: str, workspace_id: str, lang: str | None = None) -> dict:
    """The Light home as the assistant sees it: one row per entry, with this workspace's availability.

    The same ``entries_view`` the App renders, reduced to what a prompt or a read-only tool needs;
    the ``light.entries`` tool and ``assistant_section`` both read this, so they never disagree.
    ``lang`` defaults to the stored interface language (the tool and the prompt have no request)."""
    from light.mode import entries_view
    lang = lang or await ui_language_for(user_id)
    view = await entries_view(user_id, workspace_id, lang=lang)
    rows = []
    for entry in view["entries"]:
        if entry.get("action"):  # the voice card dials in place; there is no page to send anyone to
            continue
        binding = (entry.get("requires") or {}).get("binding")
        rows.append({
            "id": entry["id"], "title": entry["title"], "subtitle": entry.get("subtitle") or "",
            "availability": entry["availability"],
            "availability_label": availability_label(entry["availability"], binding, lang),
            "url": TOPIC_PATH.format(entry_id=entry["id"]),
        })
    return {"ui_mode": view["ui_mode"], "ui_language": lang, "plan_id": view["plan_id"], "desktop": view["desktop"],
            "entries": rows}


ASSISTANT_LIGHT_RULES = (
    "规则：",
    "1. 做视频、做菜单、做海报、剪自己拍的素材这几类活，在文字对话里默认引导老板去首页对应入口，并给出直达链接"
    "（首页可选素材、样片和制作风格）；老板明确说「你直接做」「不用去首页」，或者说要新建一个对话、"
    "新开一个任务去做，就用 tasks.submit 派活，并把 work_type 选成对应的 Light 工作类型"
    "（light_video / menu / poster / footage_edit），帮手会在云端完成，不需要云电脑。"
    "电话里（消息带 assistant:voice-turn 来电上下文）不适用「引导去首页」：派活规则以那段来电上下文里写的为准，"
    "work_type 照样选对应的 Light 工作类型。"
    "首页「做一条视频」可选择多镜头的爆款复刻。直接派活时，light_video 只做一段画面特写加店名。"
    "派活做口播用 spoken_video，多个镜头的其他视频用 other_video，形式没说清用 video。"
    "引导去首页时要说清这件事还没开始做、没有交给帮手，不能说「已交办」「正在处理」。",
    "2. 标着「需要云电脑」的入口，在这个账号没有云电脑时，说明需要先开通云电脑（我的 → 云电脑），"
    "不要派帮手去撞；标着「需要绑定抖音」的先引导去绑定。",
    "3. 不出现模型名、档位的内部名称、积分估算或任何技术词；价格由界面按整条显示。"
    "老板点名要用某个模型或档位做 Light 入口的活：帮手用的是页面上已选好的那款，电话和对话里都换不了，"
    "如实说一句「用页面上选好的那款做」就派活或确认，不把模型要求当成改方案的理由转给帮手，也不为此再问老板。",
    "目录有变动时可用 light.entries 工具核对。",
)


async def assistant_section(user_id: str | None, workspace_id: str | None, *, lang: str | None = None) -> str:
    """What the personal assistant is told about the interface mode, in every mode.

    Pro: one line naming the mode (plus the output-language line when the user chose an interface language in
    the App), so the main line's behaviour is unchanged. Light: that line, the language line, the home
    directory (title, purpose, this account's availability, deep link) and the three rules above."""
    mode = await ui_mode(user_id) if user_id else "pro"
    if mode != "light":
        # Only a language the user chose: the web and old Apps store none, and there the assistant keeps
        # following the user's own words (assistant/runtime.py "How you talk").
        chosen = lang or await stored_ui_language(user_id)
        return "界面模式：专业。" + (" " + output_language_line(chosen) if chosen else "")
    lang = lang or await ui_language_for(user_id)
    lines = ["界面模式：Light（功能引导）。这个人是第一次用 AI 工作台的小店老板，App 首页是下面这些入口。",
             output_language_line(lang),
             "首页目录（标题｜用途｜当前账号状态｜直达链接）："]
    if workspace_id:
        directory = await entries_directory(user_id, workspace_id, lang)
        for row in directory["entries"]:
            lines.append(f"- {row['title']}｜{row['subtitle']}｜{row['availability_label']}｜{row['url']}")
    else:
        lines.append("- （目录暂不可用，用 light.entries 工具读取）")
    lines.extend(ASSISTANT_LIGHT_RULES)
    return "\n".join(lines)
