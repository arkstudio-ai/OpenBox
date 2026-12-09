"""A refused key or permission fails the model call at once; it is never retried as an outage.

LiteLLM raises a missing or unusable key as ``AuthenticationError`` with status
500 (no response arrived), which classified as "unavailable": every call with
a bad key retried five times over about 50 s before showing the error.
"""
import httpx
import litellm
import pytest
from sqlalchemy import select

import db.base as database
from agent.model.adapter import classify_model_error
from agent.model.retry import RetryPolicy, is_retryable
from db.models.message import Message
from db.models.session import Session
from session.session import create_user_message
from tests.unit.test_durable_questions import read, state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import _harness

MISSING_KEY = ("AuthenticationError: OpenAIException - The api_key client option must be set either by passing "
               "api_key to the client or by setting the OPENAI_API_KEY environment variable")


def _missing_key() -> Exception:
    """What litellm raises before any request when the key is missing (status 500, no response)."""
    error = litellm.AuthenticationError(message=MISSING_KEY, llm_provider="openai", model="gpt-x")
    error.status_code = 500
    return error


def _refused(status: int) -> Exception:
    response = httpx.Response(status, request=httpx.Request("POST", "https://provider.invalid/v1/chat"))
    if status == 401:
        return litellm.AuthenticationError(message="invalid api key", llm_provider="openai", model="gpt-x",
                                           response=response)
    return litellm.PermissionDeniedError(message="model access denied", llm_provider="openai", model="gpt-x",
                                         response=response)


@pytest.mark.parametrize("error", [_missing_key, lambda: _refused(401), lambda: _refused(403)],
                         ids=["missing_key", "401", "403"])
def test_a_refused_key_or_permission_is_auth_and_not_retried(error):
    assert classify_model_error(error()) == "auth"
    assert is_retryable(error()) is None


async def test_the_loop_makes_one_call_with_a_refused_key_and_shows_its_error(state, monkeypatch):
    from agent import loop
    harness = _harness(monkeypatch, "baseline")
    # Retries, if any, would not wait: the test counts them instead of timing them.
    monkeypatch.setitem(loop._run_provider_attempts.__kwdefaults__, "policy", RetryPolicy(initial_delay=0))
    calls = []

    async def provider(*args, **kwargs):
        calls.append(1)
        raise _missing_key()
        yield  # an async generator, like the provider stream
    monkeypatch.setattr(harness.processor, "stream_llm", provider)
    await create_user_message("s1", "Hi", user_id="u1")

    await harness.loop.run_loop("s1", "u1")

    assert len(calls) == 1
    assert (await read(Session, "s1")).status == "error"
    async with database.get_db_session() as db:
        [reply] = (await db.scalars(select(Message).where(Message.session_id == "s1", Message.role == "assistant"))).all()
    assert reply.finish == "error" and "api_key" in reply.error["message"]
