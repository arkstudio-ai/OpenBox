"""Stop a continuing run only when the model keeps seeing the same inputs and tool receipts."""
from collections import deque
import hashlib
import json

from sqlalchemy import select

# The paging incident alternated two token counts after crossing 200 messages.
STALL_WINDOW = 10
STALL_STEPS = 8

CONTEXT_STALLED_MESSAGE = "这轮对话的上下文没有更新，已自动停止以免重复扣费。请重新发送消息继续，如仍出现请联系我们。"


def _projected_facts(messages: list[dict]):
    """Capture just the receiver-visible inputs and receipts before transient reminders."""
    for message in messages:
        if message.get("role") == "user" and not message.get("_synthetic"):
            yield ("user", message.get("content"), tuple(message.get("_images") or ()))
        elif message.get("role") == "tool":
            yield ("tool", message.get("tool_call_id"), message.get("content"))
        else:
            for item in message.get("_responses_input_items", ()):
                if item.get("type") in {"function_call_output", "tool_search_output", "tool_reference"}:
                    yield ("native", item)


class ContextStallDetector:
    """A repeated size is only a candidate. The projected frontier must repeat too."""

    def __init__(self, window: int = STALL_WINDOW, threshold: int = STALL_STEPS):
        self.threshold = threshold
        self.repeats = 0
        self._recent: deque[tuple[int, str]] = deque(maxlen=window)
        self._candidate = ()

    def capture_projection(self, messages: list[dict]) -> None:
        # The request can be rebuilt several times before its checkpoint wins.
        # Borrow its immutable content; hash just the projection that was dispatched.
        self._candidate = tuple(_projected_facts(messages))

    def dispatched_progress(self, *, continuing: bool, portable: bool) -> str | None:
        facts, self._candidate = self._candidate, ()
        if not continuing:
            return None
        digest = hashlib.sha256()
        seen = False
        for fact in facts:
            if portable and fact[0] == "native":
                continue
            seen = True
            # Each fact is a self-delimiting JSON array. Hash it separately so a
            # long run never materializes a second copy of its entire history.
            digest.update(json.dumps(fact, ensure_ascii=False, separators=(",", ":")).encode())
        return digest.hexdigest() if seen else None

    @property
    def window(self) -> int:
        return self._recent.maxlen or 0

    def observe(self, input_tokens: int | None, progress: str | None) -> bool:
        if not progress:
            # Legacy rows, compactions and completed turns
            # cannot prove a continuing sequence across this boundary.
            self.repeats = 0
            self._recent.clear()
            return False
        if not input_tokens or input_tokens < 0:
            return False
        observation = (input_tokens, progress)
        self.repeats = self.repeats + 1 if observation in self._recent else 0
        self._recent.append(observation)
        return self.repeats >= self.threshold

    async def restore(self, db, session_id: str, user_id: str) -> None:
        from db.models.message import Message
        rows = (await db.scalars(
            select(Message.tokens)
            .where(Message.session_id == session_id, Message.user_id == user_id,
                   Message.role == "assistant", Message.finish.is_not(None))
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(self.window)
        )).all()
        for tokens in reversed(rows):
            usage = tokens or {}
            self.observe(usage.get("input"), usage.get("context_progress"))
