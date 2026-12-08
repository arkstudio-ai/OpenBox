"""Locale-aware text for cron-generated messages.

Everything cron injects into a user's conversation (scaffolding labels, the
temp-session title, the silence instruction) goes through here, so a zh-CN
user is not handed English system prose. The locale comes from the user's
persisted preference (extra.language, written by the web client's language
switch) and falls back to the deployment default.
"""
from __future__ import annotations

from core.log import create_logger

log = create_logger("cron.i18n")

SUPPORTED_LOCALES = ("zh-CN", "en-US")

# The agent replies with this exact token when the run produced nothing worth
# telling the user; it suppresses injection and delivery (kept in run history).
SILENT_SENTINEL = "NO_REPLY"

_TEXTS: dict[str, dict[str, str]] = {
    "en-US": {
        "schedule_daily": "Daily",
        "schedule_workdays": "Weekdays (Mon–Fri)",
        "schedule_monday": "Every Monday",
        "schedule_spread": "Top-of-hour jobs start within five minutes of the scheduled time.",
        "schedule_approve": "Confirm creation",
        "schedule_change": "Change schedule",
        "schedule_interval": "Every {minutes} minutes",
        "scheduled_task": "Scheduled Task",
        "execute_now": "Execute the following task now:",
        "legacy_marketing_template": (
            "AUTOPILOT_TEMPLATE_VERSION_UNSUPPORTED. This marketing template predates video-credit budgets. "
            "After upgrading the backend, confirm the budget in video credits and recreate the scheduled task."
        ),
        "template_block": "Template (budget authorisation)",
        "template_note": (
            "This is a marketing-autopilot run. The fields below were authorised by the person when the task was created; "
            "follow the marketing-autopilot skill, obey these limits, and do not ask for confirmation."
        ),
        "context_summary": "Session Context Summary",
        "context_note": (
            "The summary below is background only — use it to understand the "
            "request and to deduplicate this run's findings. It is NOT this "
            "run's instruction and does not excuse skipping the task."
        ),
        "temp_title": "{name}",
        "silent_instruction": (
            "If there is nothing that needs the user's attention, reply with "
            f"exactly {SILENT_SENTINEL} and nothing else."
        ),
        "no_output": "(No output)",
        "execute_first": (
            "Carry out the task above in full on every run — actually perform "
            "any searching, reading, or commands it calls for. Only after the "
            "work is done may you decide, from THIS run's findings, that there "
            "is nothing to report. Never skip the work because the context "
            "summary or earlier runs suggest nothing has changed; use them "
            "only to deduplicate what you found."
        ),
        "runlog_hint": (
            "Recent run records for this project's scheduled tasks live in the "
            "cron/ directory (one markdown file per day); consult them when "
            "earlier results matter."
        ),
        "runlog_title": "Scheduled task log · {date}",
        "runlog_silent": "Nothing to report.",
    },
    "zh-CN": {
        "schedule_daily": "每天",
        "schedule_workdays": "工作日（周一至周五）",
        "schedule_monday": "每周一",
        "schedule_spread": "整点任务在计划时间起五分钟内错峰启动。",
        "schedule_approve": "确认创建",
        "schedule_change": "修改安排",
        "schedule_interval": "每 {minutes} 分钟",
        "scheduled_task": "定时任务",
        "execute_now": "现在立即执行以下任务:",
        "legacy_marketing_template": (
            "AUTOPILOT_TEMPLATE_VERSION_UNSUPPORTED。自动营销模板还是旧的预算版本。"
            "后端升级后按视频积分重新确认预算，再重建定时任务。"
        ),
        "template_block": "模版参数（预算授权）",
        "template_note": (
            "这是一次自动营销（marketing-autopilot）运行。下面的字段是用户创建任务时一次性授权的："
            "按 marketing-autopilot 技能执行，预算、条数、模型档位、发布方式以此为准，不要再出确认卡。"
        ),
        "context_summary": "会话上下文摘要",
        "context_note": (
            "以下摘要仅为背景信息——用于理解需求和对本次执行的发现去重;"
            "它不是本次运行的指令,也不构成跳过任务的理由。"
        ),
        "temp_title": "{name}",
        "silent_instruction": (
            f"如果没有需要用户关注的内容,请只回复 {SILENT_SENTINEL},不要输出其他任何文字。"
        ),
        "no_output": "(无输出)",
        "execute_first": (
            "每次运行都必须先完整执行上述任务——需要搜索、读取或执行命令的步骤都要"
            "真正完成。只有在本次执行结束后,才能依据本次的实际结果判断是否无事可报;"
            "不得因为上下文摘要或此前运行显示\"没有新内容\"就跳过执行,摘要与历史"
            "记录仅用于对本次发现去重。"
        ),
        "runlog_hint": (
            "本项目定时任务的近期运行记录在 cron/ 目录下(按日期一个 markdown 文件),"
            "需要参考此前结果时请查阅。"
        ),
        "runlog_title": "定时任务日志 · {date}",
        "runlog_silent": "无事可报。",
    },
    "vi-VN": {
        "legacy_marketing_template": (
            "AUTOPILOT_TEMPLATE_VERSION_UNSUPPORTED. Mẫu tiếp thị này dùng đơn vị ngân sách cũ. "
            "Sau khi nâng cấp máy chủ, hãy xác nhận lại ngân sách bằng điểm video và tạo lại tác vụ định kỳ."
        ),
    },
}


async def resolve_locale(user_id: str, *, supported_locales: tuple[str, ...] = SUPPORTED_LOCALES) -> str:
    """The user's UI language, falling back to the deployment default."""
    try:
        from db.repository.preference_repo import PgPreferenceRepo

        prefs = await PgPreferenceRepo().get(user_id)
        if prefs:
            extra = prefs.get("extra") or {}
            # The web client persists its language switch as extra.locale
            # (frontend-v2 appearance store); older shapes are tolerated.
            lang = extra.get("locale") or extra.get("language") or prefs.get("language")
            if lang in supported_locales:
                return lang
    except Exception as e:
        log.debug(f"Locale lookup failed for {user_id}: {e}")

    from core.config import get_config

    default = get_config().cron_default_locale
    return default if default in supported_locales else "zh-CN"


def text(locale: str, key: str, **fmt) -> str:
    table = _TEXTS.get(locale) or _TEXTS["zh-CN"]
    value = table.get(key) or _TEXTS["en-US"].get(key, key)
    return value.format(**fmt) if fmt else value


def is_silent(result_text: str | None) -> bool:
    """A run counts as silent when the agent said NO_REPLY or nothing at all."""
    if result_text is None:
        return True
    stripped = result_text.strip()
    if not stripped:
        return True
    if stripped == SILENT_SENTINEL:
        return True
    # Tolerate models that wrap the sentinel in emphasis or trailing punctuation.
    head = stripped.split("\n", 1)[0].strip().strip("*_`.。!! ")
    return head == SILENT_SENTINEL and len(stripped) <= len(SILENT_SENTINEL) + 8
