"""The retry policy of a model call: which failures are retried, how often and how long to wait.

``agent.model.provider_retry`` applies it. Whether a failure is transient is
decided from the stable failure code the adapters give it
(``agent.model.adapter.classify_model_error``), not from its type or text.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import random
import re

from core.log import create_logger

log = create_logger("agent.retry")

# Context overflow error patterns
OVERFLOW_PATTERNS = [
    r"prompt is too long",
    r"input is too long for requested model",
    r"exceeds the context window",
    r"input token count.*exceeds the maximum",
    r"maximum prompt length is \d+",
    r"reduce the length of the messages",
    r"maximum context length is \d+ tokens",
    r"exceeds the limit of \d+",
    r"exceeds the available context size",
    r"greater than the context length",
    r"context window exceeds limit",
    r"exceeded model token limit",
    r"context[_ ]length[_ ]exceeded",
]


class RetryableError(Exception):
    """Error that can be retried."""
    def __init__(self, message: str, status_code: int | None = None, headers: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers or {}


class ContextOverflowError(Exception):
    """Context window exceeded - do not retry, trigger compaction."""
    pass


def _error_headers(error: Exception) -> dict[str, str]:
    """Normalize Retry-After headers from OpenAI/LiteLLM/httpx errors."""
    candidates = (
        getattr(error, "headers", None),
        getattr(getattr(error, "response", None), "headers", None),
    )
    normalized: dict[str, str] = {}
    for headers in candidates:
        if not headers:
            continue
        try:
            items = headers.items()
        except AttributeError:
            continue
        for key, value in items:
            normalized[str(key).lower()] = str(value)
    return normalized


def _retry_after_seconds(value: str) -> float | None:
    """Parse either delta-seconds or the HTTP-date form of Retry-After."""
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def is_context_overflow(message: str) -> bool:
    """Check if an error message indicates context overflow."""
    return any(re.search(p, message, re.IGNORECASE) for p in OVERFLOW_PATTERNS)


#: Failure codes worth another attempt, with the label a retry shows for each.
#: ``interrupted`` is a stream that closed cleanly after partial output but
#: without the provider's finish marker (a gateway idle timeout or rolling
#: restart): it is replayed exactly like a dropped connection.
RETRY_LABELS = {
    "rate_limit": "Rate limited",
    "unavailable": "Service unavailable",
    "network": "Network error",
    "timeout": "Timeout",
    "interrupted": "Stream interrupted",
}


def is_retryable(error: Exception) -> str | None:
    """The retry label of a failure the policy retries, or None."""
    from agent.model.adapter import classify_model_error
    return RETRY_LABELS.get(classify_model_error(error))


@dataclass(frozen=True)
class RetryPolicy:
    """Every tunable of the transport retries of one model call, in one place."""

    #: Retries after the first attempt before the last failure is returned.
    attempts: int = 5
    #: Of those, replays of a stream that had already produced provisional
    #: output. Tools only run after a stream finished, so such a response has
    #: caused no side effects yet (measured 2026-11-17 on MiniMax via Bailian:
    #: HTTP 200, 2-4k output tokens, then "Internal server error. Please retry
    #: your request."), but each replay is paid for again.
    stream_replays: int = 2
    #: An unreachable gateway must not keep a call retrying for many minutes.
    #: A replayed stream's own running time does not count against it.
    window_seconds: float = 180.0
    initial_delay: float = 2.0
    backoff_factor: float = 2.0
    #: Cap of an invented delay; a server's Retry-After is honoured uncapped.
    max_delay: float = 30.0
    #: Without jitter every caller that hit the same rate limit retries on the
    #: same tick and stampedes the provider again. Spreads each invented delay
    #: over [1-f, 1+f].
    jitter: float = 0.25
    #: The first retry after a connection/TLS failure proven to have happened
    #: before the request was sent (``agent.model.gateway.PreDispatchFailure``)
    #: waits in this range: there is no upstream pressure to back off from.
    presend_delay: tuple[float, float] = (0.1, 0.25)

    def _jittered(self, seconds: float, rand: float) -> float:
        return seconds * (1.0 + self.jitter * (2.0 * rand - 1.0))

    def delay(self, attempt: int, error: Exception | None = None, rand: float | None = None) -> float:
        """Seconds to wait before retry number ``attempt`` (from 1) after ``error``.

        ``rand`` is injectable so the schedule can be asserted in tests; it
        defaults to random.random(). A server-supplied retry-after is honoured
        verbatim — jitter is only applied to delays we invented ourselves.
        """
        if rand is None:
            rand = random.random()
        headers = _error_headers(error) if error is not None else {}
        if headers:
            # 1. retry-after-ms
            if "retry-after-ms" in headers:
                try:
                    return max(0.0, float(headers["retry-after-ms"]) / 1000.0)
                except (TypeError, ValueError):
                    pass
            # 2. retry-after (seconds)
            if "retry-after" in headers:
                seconds = _retry_after_seconds(headers["retry-after"])
                if seconds is not None:
                    return seconds
            # Preserve the existing custom RetryableError contract: an API that
            # supplied headers but omitted Retry-After gets an uncapped schedule.
            if isinstance(error, RetryableError) and error.headers:
                return self._jittered(self.initial_delay * (self.backoff_factor ** (attempt - 1)), rand)

        # Only the first retry is shortened; an ongoing outage uses normal backoff.
        from agent.model.gateway import PreDispatchFailure
        if (attempt == 1 and not headers and isinstance(
                getattr(error, "_openbox_pre_dispatch", None), PreDispatchFailure)):
            low, high = self.presend_delay
            return low + (high - low) * max(0.0, min(1.0, rand))

        # No headers, exponential backoff with cap
        return self._jittered(
            min(self.initial_delay * (self.backoff_factor ** (attempt - 1)), self.max_delay),
            rand,
        )


#: The policy every model call uses unless its caller passes another.
PROVIDER_RETRY_POLICY = RetryPolicy()
