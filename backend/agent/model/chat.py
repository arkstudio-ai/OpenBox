"""The Chat Completions adapter: every model that is not on the Responses API, through LiteLLM.

Only yields stream events; tool execution is the caller's (loop.py handles it
with the correct part_id for SSE events).
"""
from __future__ import annotations

from contextlib import aclosing
from typing import Any, AsyncIterator

from agent.model.adapter import (
    TRUNCATED_REPLY_NOTE,
    ChannelRun,
    ModelRequest,
    WireRequest,
    classify_model_error,
    finish_event,
    is_run_revoked,
    joined_system,
    message_images,
    sent_tool_choice,
    settle_finish,
    tool_call_args_delta,
    tool_call_event,
    tool_call_start,
)
from agent.model.capabilities import THINKING_OUTPUT_RESERVE
from agent.timing import provider_wait
from agent.model.tool_payload import request_tool_definitions
from core.log import create_logger

log = create_logger("agent.llm")

_INTERNAL_KEYS = {"_images", "_synthetic", "_ignored", "_transient_images"}


def _finalize_message(msg: dict) -> dict:
    """Strip loop-internal keys; expand `_images` into multimodal content."""
    if not any(k in msg for k in _INTERNAL_KEYS):
        return msg
    out = {k: v for k, v in msg.items() if k not in _INTERNAL_KEYS}
    images = message_images(msg)
    if images:
        parts: list[dict] = []
        text = out.get("content")
        if isinstance(text, str) and text:
            parts.append({"type": "text", "text": text})
        parts.extend({"type": "image_url", "image_url": {"url": u}} for u in images)
        out["content"] = parts
    return out


def build_litellm_messages(system: list[str], messages: list[dict], model_id: str) -> list[dict]:
    """The Chat Completions message list exactly as sent, cache markers included."""
    llm_messages = []
    if system:
        llm_messages.append({"role": "system", "content": joined_system(system)})
    llm_messages.extend(messages)

    # Multimodal: messages carry image URLs out-of-band (_images) so every
    # earlier pass works on plain strings. Convert to OpenAI-style content
    # arrays here, at the last moment, and drop loop-internal keys.
    llm_messages = [_finalize_message(m) for m in llm_messages]

    # Some providers (OpenAI-compatible proxies) reject conversations ending
    # with an assistant message ("assistant prefill not supported").
    # Ensure the conversation ends with a user or tool message.
    if llm_messages and llm_messages[-1].get("role") == "assistant":
        llm_messages.append({"role": "user", "content": "Continue."})

    from agent.caching import apply_caching
    return apply_caching(llm_messages, model_id)


def history_has_tool_calls(messages: list[dict]) -> bool:
    """Check if any message in history contains tool call/result content.

    Used to determine if a _noop tool should be added for LiteLLM proxy compatibility.
    """
    for msg in messages:
        role = msg.get("role", "")
        if role == "tool":
            return True
        content = msg.get("content", "")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("tool-call", "tool-result", "tool_use", "tool_result"):
                    return True
        # Check for tool_calls in assistant messages
        if role == "assistant" and msg.get("tool_calls"):
            return True
    return False


class ChatCompletionsAdapter:
    """LiteLLM ``acompletion`` with ``stream=True``; one pooled SDK client for OpenAI-compatible routes."""

    channel = "litellm"

    def build_request(self, request: ModelRequest, run: ChannelRun) -> WireRequest:
        model_id = request.model_id
        llm_messages = build_litellm_messages(request.system, request.messages, model_id)

        # LiteLLM/Anthropic proxy compatibility: the same production builder
        # also owns the synthetic _noop definition so budget measurement cannot
        # report an empty payload while the adapter sends one.
        tool_schemas = request_tool_definitions(
            request.tools,
            "litellm",
            include_noop=not request.tools and history_has_tool_calls(llm_messages),
        )

        # Variant-specific parameters (thinking budget, reasoning effort, etc.)
        variant_kwargs = request.variant_kwargs
        if variant_kwargs:
            if request.variant:
                log.info(f"Variant '{request.variant}' for {model_id}: {variant_kwargs}")
            else:
                log.info(f"Default thinking for {model_id}: {variant_kwargs}")

        # For OpenAI-compatible proxies, pass reasoning params via extra_body
        # so they go through unmodified. DeepSeek also needs this path: the
        # LiteLLM 1.81 native transform reduces every non-none effort to merely
        # `thinking.enabled`, which would make low/high/max indistinguishable.
        capabilities = request.capabilities
        extra_body = {}
        direct_kwargs = {}
        if variant_kwargs and capabilities.reasoning_in_extra_body:
            extra_body = dict(variant_kwargs)
            log.info(f"Sending reasoning parameters via extra_body: {extra_body}")
        else:
            # Native providers (Anthropic, etc.): use top-level params
            direct_kwargs = variant_kwargs

        # The image-caption path retains its separate 30-second operational
        # deadline. Chat transport and gateway observation share the model's
        # configured limits instead of silently overriding one another.
        limits = run.progress_limits() if request.purpose != "asset_description" else None
        call_kwargs = {
            "model": model_id,
            "messages": llm_messages,
            "tools": tool_schemas if tool_schemas else None,
            "stream": True,
            "stream_options": {"include_usage": True},
            # Already above any thinking budget: Anthropic draws the budget
            # out of max_tokens and requires max_tokens to exceed it.
            "max_tokens": request.output_tokens,
            **request.provider_kwargs,
            **direct_kwargs,
            "timeout": run.transport_timeout(limits),
            "num_retries": 0,
        }
        if extra_body:
            call_kwargs["extra_body"] = extra_body
        if capabilities.cache_key_param and request.cache_key:
            # LiteLLM forwards this request-level OpenAI parameter. Putting it
            # on a message is ineffective because the OpenAI transformer
            # strips message cache metadata.
            call_kwargs["prompt_cache_key"] = request.cache_key
        # Provider options (provider.<slot>.options.max_tokens) are merged
        # after the allowance and may lower it again. Anthropic draws the
        # thinking budget OUT of max_tokens and rejects a request whose
        # max_tokens does not exceed it, so the merged value is checked here.
        thinking = direct_kwargs.get("thinking")
        budget = thinking.get("budget_tokens") if isinstance(thinking, dict) else None
        if budget and call_kwargs["max_tokens"] <= budget:
            call_kwargs["max_tokens"] = budget + THINKING_OUTPUT_RESERVE
        tool_choice = sent_tool_choice(request.tool_choice, tool_schemas)
        if tool_choice:
            call_kwargs["tool_choice"] = tool_choice
        return WireRequest(call_kwargs, limits=limits)

    def classify_error(self, error: BaseException) -> str:
        return classify_model_error(error)

    async def stream(self, request: ModelRequest, run: ChannelRun) -> AsyncIterator[dict]:
        from agent.model.gateway import Observation, close_stream, sdk_client
        model_id = request.model_id
        response = observation = None
        outcome, gateway_error = "cancelled", None
        try:
            import litellm

            # Enable LiteLLM compatibility features for thinking models:
            # - modify_params: auto-handle thinking_blocks in multi-turn tool-calling
            #   (drops thinking param if thinking_blocks missing in history)
            # - drop_params: drop unsupported params when switching providers
            # - reasoning_auto_summary: for GPT-5 models, automatically request a
            #   readable reasoning summary (otherwise reasoning is encrypted/hidden)
            litellm.modify_params = True
            litellm.drop_params = True
            litellm.reasoning_auto_summary = True

            wire = self.build_request(request, run)
            call_kwargs, limits = wire.body, wire.limits
            await run.open(call_kwargs, capture_level="adapter_input")
            observation = Observation(model_id, request.purpose,
                first_seconds=limits.first_progress if limits else None,
                idle_seconds=limits.idle if limits else None)
            if request.capabilities.openai_compatible and "client" not in call_kwargs:
                client = sdk_client(request.provider_kwargs, call_kwargs["timeout"])
                if client is not None:
                    call_kwargs["client"] = client
            with provider_wait():
                response = await observation.dispatch(lambda: litellm.acompletion(**call_kwargs))

            tool_calls: dict[int, dict[str, Any]] = {}
            stream_usage: dict = {}  # Captured from the final chunk(s)
            provider_finish_reason = None
            received_text = False

            async with aclosing(observation.chunks(response)) as observed, aclosing(
                    run.chunks(observed)) as chunks:
                async for chunk in chunks:
                    # Capture usage from any chunk that carries it (typically the final one).
                    # With stream_options={"include_usage": True}, the provider sends a
                    # final chunk with choices=[] and usage filled.
                    usage = getattr(chunk, "usage", None)
                    if usage:
                        run.merge_usage(stream_usage, usage)
                        if stream_usage:
                            yield await run.usage(stream_usage)

                    if chunk.choices and chunk.choices[0].finish_reason:
                        # Preserve the terminal reason across a final usage-only
                        # chunk. A closed stream is not proof of a full summary.
                        provider_finish_reason = chunk.choices[0].finish_reason
                    delta = chunk.choices[0].delta if chunk.choices else None
                    if not delta:
                        continue

                    # Reasoning/thinking content. LiteLLM standardizes it across
                    # providers (Anthropic thinking, OpenAI reasoning, DeepSeek R1)
                    # as delta.reasoning_content.
                    reasoning = getattr(delta, "reasoning_content", None)
                    if reasoning:
                        yield {"type": "reasoning_delta", "text": reasoning}

                    if delta.content:
                        received_text = True
                        yield {"type": "text_delta", "text": delta.content}

                    # Tool calls (accumulate chunks + emit streaming events)
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            if tc.index is not None:
                                if tc.index < 0:
                                    raise ValueError("Negative Chat tool call index")
                                entry = tool_calls.setdefault(tc.index, {"id": "", "name": "", "args": "", "_started": False})
                                for field, value in (("id", tc.id), ("name", tc.function.name if tc.function else None)):
                                    if value:
                                        if entry[field] and value != entry[field]:
                                            raise ValueError(f"Chat tool call {field} changed before completion")
                                        entry[field] = value
                                if tc.function and tc.function.arguments:
                                    entry["args"] += tc.function.arguments
                                if entry["name"] and not entry["_started"]:
                                    entry["_started"] = True
                                    yield tool_call_start(tc.index, entry["name"], entry["id"])
                                if tc.function and tc.function.arguments and entry["_started"]:
                                    yield tool_call_args_delta(tc.index, tc.function.arguments)

            # Fallback: LiteLLM's CustomStreamWrapper may strip usage from chunks
            # and store it in _hidden_params after full consumption.
            if not stream_usage:
                hidden = getattr(response, "_hidden_params", {})
                if isinstance(hidden, dict):
                    hp_usage = hidden.get("usage", None)
                    if hp_usage:
                        run.merge_usage(stream_usage, hp_usage)
                # Also try response.usage (some LiteLLM versions set it after iteration)
                if not stream_usage:
                    resp_usage = getattr(response, "usage", None)
                    if resp_usage:
                        run.merge_usage(stream_usage, resp_usage)

            log.info(f"Stream usage for {model_id}: {stream_usage}")

            # Usage also arrives through LiteLLM's post-stream fallback on some routes.
            if stream_usage:
                yield await run.usage(stream_usage)
            # CustomStreamWrapper fabricates a final "stop" when the upstream
            # closes without a terminal chunk. For OpenAI-compatible streams its
            # received_finish_reason is the upstream evidence; the emitted chunk
            # alone cannot prove that even a short filename arrived in full.
            from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
            if request.capabilities.openai_compatible and isinstance(response, CustomStreamWrapper):
                provider_finish_reason = response.received_finish_reason
            truncated = settle_finish(request.purpose, provider_finish_reason,
                                      received_text=received_text, has_tool_calls=bool(tool_calls))
            if tool_calls and max(tool_calls) + 1 != len(tool_calls):
                raise ValueError("Missing Chat tool call index")
            calls = [tool_call_event(tc["name"], tc["args"], tc["id"], request.tools)
                     for _, tc in sorted(tool_calls.items())]
            await run.complete(provider_finish_reason)
            outcome = "completed"

            # Yield tool calls for the caller to execute
            if tool_calls:
                for event in calls:
                    yield event
                yield finish_event("tool_calls", stream_usage)
            elif truncated:
                log.warning("Reply for %s stopped at the output limit; kept as truncated", model_id)
                yield {"type": "text_delta", "text": TRUNCATED_REPLY_NOTE}
                yield finish_event("stop", stream_usage, truncated=True)
            else:
                yield finish_event("stop", stream_usage)

        except Exception as e:
            outcome, gateway_error = "failed", e
            if observation is not None:
                observation.annotate_error(e)
            if is_run_revoked(e):
                raise
            event = await run.fail(e)
            log.error(f"LiteLLM error [{self.classify_error(e)}]: {e}")
            yield event
        finally:
            try:
                await close_stream(response)
            except Exception as close_error:
                log.warning("Model stream close failed error=%s", type(close_error).__name__)
            finally:
                if observation is not None:
                    observation.finish(outcome, gateway_error)
            await run.close()


CHAT_COMPLETIONS = ChatCompletionsAdapter()
