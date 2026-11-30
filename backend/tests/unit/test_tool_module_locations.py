"""Verify old tool imports, live patch targets and kernel scanner coverage after relocation."""
from importlib import import_module
from pathlib import Path

import pytest

from tests.unit import test_kernel_import_direction as guard
from tool.legacy_modules import LEGACY_MODULES


@pytest.mark.parametrize(("former", "target"), sorted(LEGACY_MODULES.items()))
def test_tool_alias_and_monkeypatch_reach_canonical_module(former, target, monkeypatch):
    old = import_module(f"tool.{former}")
    canonical = import_module(target)
    assert old is canonical
    assert getattr(import_module("tool"), former) is canonical
    assert canonical.__name__ == target
    assert Path(canonical.__file__).resolve() == (guard.BACKEND / target.replace(".", "/")).with_suffix(".py")
    marker = object()
    monkeypatch.setattr(f"tool.{former}._location_test", marker, raising=False)
    assert canonical._location_test is marker


def test_every_relocated_tool_keeps_its_layer_and_scan_coverage():
    framework = set("""
        argument_repair batch capability_search filetime invalid platform_plugins plugin_lifecycle
        registry sensitive_paths tool truncation
    """.split())
    general = set("""
        apply_patch bash browser_action browser_mode computer cron_tool edit glob_tool grep mcp_tool
        multiedit plan question_tool read share_file skill_manage skill_tool task todo_tool view_image
        web_fetch web_search write
    """.split())
    scanned = set(guard.kernel_files())
    assert len(set(LEGACY_MODULES.values())) == len(LEGACY_MODULES) == 67
    for former, target in LEGACY_MODULES.items():
        expected = "kernel" if former in framework else "exec+ext" if former in general else "products"
        assert guard.layer_of(f"tool.{former}") == guard.layer_of(target) == expected
        physical = (guard.BACKEND / target.replace(".", "/")).with_suffix(".py")
        assert (physical in scanned) == (expected == "kernel"), target
