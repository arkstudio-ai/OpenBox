"""Every model id the repository configures, pinned at the request it sends.

For each configuration the repository ships (``backend/openbox.jsonc.example``,
the defaults in ``core/config.py`` and the pinned product chat tier) and each
model id it names, this records what ``stream_llm`` hands the adapter: which
channel sends the request and the exact provider body (credentials redacted)
for the default reasoning, every tier the model offers, visual inspection and
a caller's own output allowance. ``fixtures/model_request_snapshots.json``
holds the result; ``OPENBOX_WIRE_UPDATE=1`` rewrites it, so an intended change
is a reviewable diff.

No network: the adapters' ``stream`` builds the request and stops there.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from agent.extensions import KernelExtensions, use
from agent.model import llm
from agent.model.chat import ChatCompletionsAdapter
from agent.model.responses import ResponsesAdapter
from core.config import OpenBoxConfig, _strip_json_comments
from tool.framework.permission_subjects import PermissionSubjects
from tool.framework.tool import ToolContext, ToolInfo, ToolResult

BACKEND = Path(__file__).resolve().parents[2]
GOLDEN = BACKEND / "tests" / "fixtures" / "model_request_snapshots.json"
UPDATE = os.environ.get("OPENBOX_WIRE_UPDATE") == "1"
#: Ids the reasoning table names on their own, as the deployments route them.
NAMED_IN_CODE = ("openai/gemini-4-neon-xhigh", "openai/gemini-4-carbon-high", "openai/gemini-3.8-flash-tiered")
SECRET_KEYS = frozenset({"api_key", "api_base", "base_url", "client", "organization", "Authorization"})


def _configs() -> dict[str, OpenBoxConfig]:
    example = json.loads(_strip_json_comments((BACKEND / "openbox.jsonc.example").read_text()))
    return {
        "example": OpenBoxConfig(**example),
        "default": OpenBoxConfig(),
        "product_chat": OpenBoxConfig(model_tiers={"product_chat": True}),
    }


def _model_ids(config: OpenBoxConfig, name: str) -> list[str]:
    """Every chat model id the configuration names: the default, the catalogue and helper routes."""
    found: list[str] = []

    def walk(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for child, item in value.items():
                walk(item, child)
        elif isinstance(value, list):
            for item in value:
                walk(item, key)
        elif isinstance(value, str) and "/" in value and (key.endswith("model") or key == "id"):
            found.append(value)

    walk(config.model_dump())
    if name == "default":
        found += NAMED_IN_CODE
    return list(dict.fromkeys(found))


class _Args(BaseModel):
    path: str = Field(description="file to read")


async def _run(_args, _ctx):
    return ToolResult(output="ok")


TOOLS = {"read": ToolInfo(id="read", description="Read a file", parameters=_Args, execute=_run,
                          permission_subjects=PermissionSubjects(targets=lambda args, workdir: [args.get("path", "")]))}
MESSAGES = [{"role": "user", "content": "hi"}]


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: ("<set>" if key in SECRET_KEYS and item else _redact(item)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


async def _sent(monkeypatch, config: OpenBoxConfig, model_id: str, **request) -> dict:
    sent: list[dict] = []

    def recording(adapter):
        async def stream(self, model_request, run):
            wire = self.build_request(model_request, run)
            sent.append({"channel": self.channel, "body": _redact(wire.body),
                         **({"url": wire.url.split("?", 1)[0].rsplit("/", 1)[-1]} if wire.url else {})})
            yield {"type": "finish", "reason": "stop"}
        monkeypatch.setattr(adapter, "stream", stream)

    recording(ChatCompletionsAdapter)
    recording(ResponsesAdapter)
    monkeypatch.setattr("core.config.get_config", lambda: config)
    with use(KernelExtensions()):
        async for _event in llm.stream_llm(
                None, ["System"], MESSAGES, TOOLS, model_id, ToolContext(session_id="s", user_id="u"),
                cache_key="k" * 64, **request):
            pass
    assert len(sent) == 1
    return sent[0]


async def _snapshot(monkeypatch) -> dict:
    out: dict[str, dict] = {}
    for name, config in _configs().items():
        rows: dict[str, dict] = {}
        for model_id in _model_ids(config, name):
            monkeypatch.setattr("core.config.get_config", lambda: config)
            variants = llm.reasoning_profile(model_id).variants
            cases: dict[str, dict] = {"default": {}}
            cases.update({f"variant={variant}": {"variant": variant} for variant in variants})
            cases["visual_inspection"] = {"visual_inspection": True}
            cases["max_output_tokens=8192"] = {"max_output_tokens": 8192}
            rows[model_id] = {case: await _sent(monkeypatch, config, model_id, **request)
                              for case, request in cases.items()}
        out[name] = rows
    return out


@pytest.mark.asyncio
async def test_configured_models_send_the_recorded_requests(monkeypatch):
    actual = json.loads(json.dumps(await _snapshot(monkeypatch), sort_keys=True))
    if UPDATE or not GOLDEN.exists():
        GOLDEN.write_text(json.dumps(actual, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
        if not UPDATE:
            pytest.fail(f"wrote {GOLDEN.name}; review and commit it")
    expected = json.loads(GOLDEN.read_text())
    assert actual.keys() == expected.keys()
    for name in expected:
        assert actual[name].keys() == expected[name].keys(), name
        for model_id in expected[name]:
            assert actual[name][model_id] == expected[name][model_id], (name, model_id)
