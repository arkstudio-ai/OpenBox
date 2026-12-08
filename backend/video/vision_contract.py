"""Structured visual reports across the configured OpenAI-compatible providers."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict


def selected_model(model_id: str | None = None) -> str:
    """Use the model bound to the production turn, when it has one."""
    if model_id:
        return model_id
    from core.config import get_config

    return get_config().model


class ReportTruncated(ValueError):
    """The reply reached its output allowance before the report was whole."""


class _Report(BaseModel):
    """Carrier for the report a function's schema (``raw_schema``) declares."""

    model_config = ConfigDict(extra="allow")


async def _unused(args, ctx):  # the report is read from the call, never executed
    raise RuntimeError("a visual report function is not executed")


async def report(ctx, model: str, content: list[dict], function: dict | None, *, billing_kind: str, max_tokens: int,
                 metered: bool = False) -> tuple[str, Any]:
    """One visual report through the model profile (``agent.model.llm.complete``).

    The model's visual-inspection effort, its output allowance capped at
    ``max_tokens``, the response deadlines and retries of transient failures
    come from the profile. With ``function`` the model is asked to call it and
    its arguments are the report, or the same JSON written as text. ``metered``
    is False for a reading priced as part of another charge; ``billing_kind``
    is then the call's label (the charge that prices it), and its meter's kind
    when metered.
    Returns ``(report text, Completion)``.
    """
    from agent.model.llm import OutputLimitReached, complete
    from tool.framework.tool import define_tool

    tools = None if function is None else {function["name"]: define_tool(
        function["name"], description=function.get("description", ""), parameters=_Report, execute=_unused,
        sandbox_required=False, raw_schema=function["parameters"])}
    try:
        reply = await complete(
            model, ctx, [{"role": "user", "content": content}], billing_kind=billing_kind, tools=tools,
            tool_choice=None if function is None else _report_choice(model), visual_inspection=True,
            max_output_tokens=max_tokens, metered=metered)
    except OutputLimitReached as exc:
        raise ReportTruncated("Visual report was truncated before its structured output finished") from exc
    arguments = None if function is None else reply.arguments(function["name"])
    # Validate content with the caller's schema. Never treat reasoning as evidence.
    return (reply.text if arguments is None else json.dumps(arguments, ensure_ascii=False)), reply


def _report_choice(model: str) -> str:
    # Bailian MiniMax accepts only tool_choice auto.
    return "auto" if "minimax-m3.1-flash" in model.lower() else "required"


def request_options(model: str, function: str | None, provider: dict, *, reasoning_effort: str | None = None) -> dict:
    options = dict(provider)
    if function:
        options["tool_choice"] = {"type": "function", "function": {"name": function}}
    if model.startswith("openai/gpt-6"):
        # Leave room for the visual report within the short token budget.
        options["extra_body"] = {
            **(options.get("extra_body") or {}), "reasoning_effort": reasoning_effort or "low",
        }
    elif "minimax-m3.1-flash" in model.lower():
        # Bailian MiniMax only supports auto; its default max reasoning can use
        # the entire short visual-report budget without emitting the report.
        # extra_body bypasses LiteLLM's stale model-specific parameter allowlist.
        if function:
            options["tool_choice"] = "auto"
        options["extra_body"] = {
            **(options.get("extra_body") or {}), "reasoning_effort": "medium",
        }
    return options


def output(response, function: str) -> str:
    choice = response.choices[0]
    if getattr(choice, "finish_reason", None) == "length":
        raise ValueError("Visual report was truncated before its structured output finished")
    for call in getattr(choice.message, "tool_calls", None) or []:
        if call.function.name == function:
            return call.function.arguments
    # Validate content with the caller's schema. Never treat reasoning as evidence.
    return choice.message.content or ""


def response_evidence(response, content: str) -> dict:
    usage = getattr(response, "usage", None)
    return {
        "output": content,
        "finish_reason": getattr(response.choices[0], "finish_reason", None),
        "usage": usage.model_dump() if hasattr(usage, "model_dump") else None,
    }
