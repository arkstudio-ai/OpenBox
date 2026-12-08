"""Every kind introduced at a production billing call site needs classification."""

import ast
from pathlib import Path

import pytest

from billing.meter import meter_for_usage


def test_production_charge_kinds_have_a_meter():
    backend = Path(__file__).resolve().parents[2]
    media_calls = {"settle", "settle_locked", "media.settle", "media.settle_locked"}
    injected_names = {"media.USAGE_KIND": "video_compose", "ANALYZE_KIND": "footage_analyze"}
    for directory in backend.iterdir():
        if not directory.is_dir() or directory.name in {"tests", "db"} or directory.name.startswith("."):
            continue
        for file in directory.rglob("*.py"):
            body = file.read_text()
            if not any(marker in body for marker in ("billing_kind", "UsageMeter.start", "settle(", "settle_locked(")):
                continue
            tree = ast.parse(body)
            constants = {
                node.targets[0].id: node.value.value
                for node in tree.body
                if isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant)
            }
            for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
                target = ast.unparse(call.func)
                keys = {item.arg: item.value for item in call.keywords}
                value = keys.get("billing_kind")
                if value is None and (target == "UsageMeter.start" or target in media_calls):
                    value = keys.get("kind")
                if value is None:
                    continue
                name = ast.unparse(value)
                if (file.relative_to(backend).as_posix(), name) in {
                    ("agent/model/llm.py", "billing_kind"), ("billing/media.py", "kind"),
                    ("billing/plugin.py", "kind"), ("video/vision_contract.py", "billing_kind"),
                }:
                    continue  # Forwarded at a shared boundary, classified by its caller.
                kind = value.value if isinstance(value, ast.Constant) else {**injected_names, **constants}.get(name)
                assert isinstance(kind, str), f"Unresolved usage kind at {file.name}:{call.lineno}: {name}"
                meter_for_usage(kind)


@pytest.mark.parametrize(("kind", "meter"), [
    ("video_analyze", "gpt"),
    ("hot_trends", "gpt"),
    ("narration_script", "gpt"),
    ("footage_analyze", "video"),
    ("asset_description", "video"),
    ("voice_synthesis", "video"),
    ("video_transcribe", "video"),
])
def test_usage_obeys_product_meter_assignment(kind, meter):
    assert meter_for_usage(kind) == meter


def test_unknown_kind_requires_explicit_classification():
    with pytest.raises(ValueError, match="No billing meter"):
        meter_for_usage("new_charge")
