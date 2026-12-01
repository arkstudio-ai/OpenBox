"""Demo-only business operation log (branch demo/expert-panel-20261130).

Nothing is recorded for this: the log is read back from what the enterprise
actually did — conversations and projects it opened, files it uploaded or the
assistant produced, scheduled tasks and their runs, videos, publishing and
platform authorisations. Every row is a real record with its real timestamp;
the account does not know which login acted, so there is no operator column.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from core.log import create_logger
from db.base import get_db_session

log = create_logger("demo_oplog")

_PLATFORMS = {"douyin": "抖音", "kuaishou": "快手", "xiaohongshu": "小红书", "wechat_channels": "视频号",
              "meituan": "美团", "laike": "抖音来客"}


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat(timespec="seconds")


def _clip(text: str | None, fallback: str) -> str:
    text = " ".join((text or "").split())
    return (text[:80] + "…") if len(text) > 80 else (text or fallback)


async def _rows(stmt, shape) -> list[dict]:
    """One source; a table this deployment lacks must not empty the whole log."""
    try:
        async with get_db_session() as db:
            return [shape(row) for row in (await db.execute(stmt)).all()]
    except Exception as exc:  # noqa: BLE001 - best effort, per source
        log.warning("demo oplog source failed: %s", str(exc)[:200])
        return []


async def operation_log(user_id: str, limit: int = 200) -> list[dict]:
    """The account's operations, newest first: ``{at, kind, detail}``."""
    from db.models.cron import CronJob, CronRun
    from db.models.file_asset import FileAsset
    from db.models.platform_account import PlatformAccount
    from db.models.project import Project
    from db.models.publish_job import PublishJob
    from db.models.session import Session
    from db.models.video_job import VideoJob

    def top(model, *cols, where=()):
        return (select(model.created_at, *cols).where(*where)
                .order_by(model.created_at.desc()).limit(limit))

    out: list[dict] = []
    out += await _rows(
        top(Session, Session.title,
            where=(Session.user_id == user_id, Session.kind == "normal", Session.parent_id.is_(None))),
        lambda r: {"at": _iso(r[0]), "kind": "新建对话", "detail": _clip(r[1], "未命名对话")})
    out += await _rows(
        # The default project comes with the account; nobody created it.
        top(Project, Project.name, where=(Project.user_id == user_id, Project.name != "默认空间")),
        lambda r: {"at": _iso(r[0]), "kind": "新建项目", "detail": _clip(r[1], "未命名项目")})
    out += await _rows(
        top(FileAsset, FileAsset.name, FileAsset.source,
            where=(FileAsset.user_id == user_id, FileAsset.status == "ready", FileAsset.transient.is_(False))),
        lambda r: {"at": _iso(r[0]), "kind": "上传文件" if r[2] == "user" else "助手产出文件",
                   "detail": _clip(r[1], "文件")})
    out += await _rows(
        top(CronJob, CronJob.name, where=(CronJob.user_id == user_id,)),
        lambda r: {"at": _iso(r[0]), "kind": "新建定时任务", "detail": _clip(r[1], "定时任务")})
    out += await _rows(
        select(CronRun.started_at, CronJob.name, CronRun.status)
        .join(CronJob, CronJob.id == CronRun.job_id).where(CronRun.user_id == user_id)
        .order_by(CronRun.started_at.desc()).limit(limit),
        lambda r: {"at": _iso(r[0]), "kind": "执行定时任务",
                   "detail": _clip(r[1], "定时任务") + ("（失败）" if r[2] in ("failed", "error") else "")})
    out += await _rows(
        top(VideoJob, VideoJob.prompt, where=(VideoJob.user_id == user_id, VideoJob.kind == "segment")),
        lambda r: {"at": _iso(r[0]), "kind": "生成视频", "detail": _clip(r[1], "视频片段")})
    out += await _rows(
        top(PublishJob, PublishJob.title, PublishJob.platform, where=(PublishJob.user_id == user_id,)),
        lambda r: {"at": _iso(r[0]), "kind": "发布内容",
                   "detail": f"{_PLATFORMS.get(r[2], r[2])}：{_clip(r[1], '未命名内容')}"})
    out += await _rows(
        top(PlatformAccount, PlatformAccount.nickname, PlatformAccount.platform,
            where=(PlatformAccount.bound_by_user_id == user_id,)),
        lambda r: {"at": _iso(r[0]), "kind": "授权平台账号",
                   "detail": f"{_PLATFORMS.get(r[2], r[2])}：{_clip(r[1], '账号')}"})

    out = [row for row in out if row["at"]]
    out.sort(key=lambda row: row["at"], reverse=True)
    return out[:limit]
