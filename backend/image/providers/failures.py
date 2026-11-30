"""Evidence for image request rejection, pending or uncertain delivery, and terminal failure."""
from __future__ import annotations

import re
from dataclasses import dataclass

NOT_SENT = "_openbox_image_request_not_sent"


def mark_not_sent(exc: BaseException) -> None:
    try:
        setattr(exc, NOT_SENT, True)
    except Exception:  # pragma: no cover - an exception type without __dict__
        pass


class ImageTaskRejected(RuntimeError):
    """The provider refused the request before accepting a billable task."""

    def __init__(self, kind: str, reason: str, *, status: int | None = None,
                 code: str | None = None, detail: str = ""):
        super().__init__(reason)
        self.kind, self.reason, self.status, self.code, self.detail = kind, reason, status, code, detail


class ImageTaskFailed(RuntimeError):
    """An accepted task ended FAILED/CANCELLED: final, and no image exists."""

    def __init__(self, task_id: str, message: str, *, code: str | None = None):
        super().__init__(message)
        self.task_id, self.message, self.code = task_id, message, code


class ImageTaskPending(RuntimeError):
    """An accepted task has no downloadable image yet; reconcile, never resubmit."""

    def __init__(self, task_id: str, reason: str):
        super().__init__(reason)
        self.task_id, self.reason = task_id, reason


#: 4xx answers that may still describe an accepted request (a timed-out or
#: duplicate in-flight one), so they keep the unknown-outcome protection.
_AMBIGUOUS_4XX = frozenset({408, 409, 499})
QUOTA_HINTS = ("quota", "balance", "billing", "credit", "余额", "额度", "欠费", "充值")
CONTENT_HINTS = ("moderation", "content_policy", "content policy", "safety", "sensitive",
                  "违规", "敏感", "审核")
_REDACTIONS = (
    (re.compile(r"</?[A-Za-z][^<>]*>"), " "),
    (re.compile(r"https?://\S+"), "[url]"),
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{6,}"), "[redacted]"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?key[A-Za-z_-]*|secret|token|password|signature|sig)"
                r"(\s*[=:]\s*)[^\s,;&\"']+"), r"\1\2[redacted]"),
    (re.compile(r"[A-Za-z0-9+/=_-]{40,}"), "[redacted]"),
)


@dataclass(frozen=True)
class ProviderFailure:
    """One provider-call failure, split by whether the request was accepted."""

    definite: bool  # provably not accepted: no image produced, nothing charged
    kind: str
    status: int | None
    detail: str  # redacted, truncated provider text; "" when there is none
    reason: str  # short cause for logs and the unknown-outcome message

    @property
    def retryable(self) -> bool:
        return self.kind in {"invalid_request", "content_policy", "rate_limit", "not_sent"}


def redact_provider_text(text: str, limit: int = 300) -> str:
    """Provider text minus markup, URLs and anything shaped like a credential."""
    value = str(text)
    for pattern, replacement in _REDACTIONS:
        value = pattern.sub(replacement, value)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _provider_error_text(exc: BaseException) -> str:
    body = getattr(exc, "body", None)
    message = None
    if isinstance(body, dict):
        message = body.get("message") or body.get("msg") or body.get("detail") or body.get("error")
    elif isinstance(body, str):
        message = body
    return redact_provider_text(str(message or getattr(exc, "message", None) or exc))


def _rejection_kind(status: int, exc: BaseException, detail: str) -> str:
    code = str(getattr(exc, "code", None) or "").lower()
    text = f"{code} {detail}".lower()
    if status == 402 or (status in (401, 403, 429) and any(h in text for h in QUOTA_HINTS)):
        return "quota"
    if status in (401, 403):
        return "permission"
    if status == 429:
        return "rate_limit"
    if status == 404:
        return "not_found"
    if any(hint in text for hint in CONTENT_HINTS):
        return "content_policy"
    return "invalid_request" if status in (400, 413, 415, 422) else "rejected"


def classify_provider_failure(exc: BaseException) -> ProviderFailure:
    """Split failures into proven refusals and possibly-accepted requests.

    Proven refusals are an HTTP 4xx answer (other than 408/409/499) and a
    request that never left this process. Everything after a request may have
    reached the provider (timeouts, 5xx, dropped connections, unusable 200
    responses, undownloadable image URLs) keeps the no-resubmit protection.
    """
    import httpx
    import openai

    if getattr(exc, NOT_SENT, False):
        return ProviderFailure(True, "not_sent", None, "",
                                f"{type(exc).__name__} before the request was sent")
    if isinstance(exc, ImageTaskRejected):
        return ProviderFailure(True, exc.kind, exc.status, exc.detail or exc.reason, exc.reason)
    if isinstance(exc, openai.APIStatusError):
        status, detail = exc.status_code, _provider_error_text(exc)
        if 400 <= status < 500 and status not in _AMBIGUOUS_4XX:
            return ProviderFailure(True, _rejection_kind(status, exc, detail), status, detail,
                                    f"HTTP {status}")
        return ProviderFailure(False, "unknown", status, detail,
                                f"HTTP {status} after the request was sent")
    if isinstance(exc, openai.APIConnectionError):
        cause = exc.__cause__
        if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                              httpx.ProxyError, httpx.UnsupportedProtocol)):
            return ProviderFailure(True, "not_sent", None, "",
                                    f"{type(cause).__name__}: no connection was established")
        if isinstance(exc, openai.APITimeoutError):
            return ProviderFailure(False, "unknown", None, "",
                                    "no answer within the timeout after the request was sent")
        return ProviderFailure(False, "unknown", None, "",
                                "the connection dropped after the request was sent")
    return ProviderFailure(False, "unknown", None, redact_provider_text(str(exc)),
                            f"{type(exc).__name__} while reading the provider response")
