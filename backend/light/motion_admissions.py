"""Release switch for new motion template work; existing receipts can drain."""

import os

from light.mode import LightError

ENV = "OPENBOX_MOTION_ADMISSIONS_PAUSED"
CODE = "MOTION_ADMISSIONS_PAUSED"
MESSAGE = "动作模板维护中，暂时无法修改、发起新生成或发布。已提交的任务可以继续查看进度。"


def paused() -> bool:
    return os.getenv(ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def require_open() -> None:
    if paused():
        raise LightError(CODE, MESSAGE, 503)
