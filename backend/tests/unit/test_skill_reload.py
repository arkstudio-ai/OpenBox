"""Host Skills are re-read from disk on a long-lived server.

A process cache used to be filled once and never invalidated, so adding or
editing a Skill did nothing until a restart and the stale description kept
going out to the model. The registry now compares each host root's revision on
every snapshot; same-size edits with a preserved mtime and edits during a scan
are covered in test_skill_provider_lifecycle.py.
"""
import shutil
from pathlib import Path

import pytest

from skill.provider import ScopeKey, create_default_skill_registry


def write_skill(base: Path, name: str, description: str, extra: str = "") -> Path:
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n{extra}---\nbody of {description}")
    return d


@pytest.fixture
def skills_dir(tmp_path, monkeypatch):
    base = tmp_path / ".openbox" / "skills"
    base.mkdir(parents=True)
    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), (base,)))
    return base


@pytest.fixture
async def registry(skills_dir):
    # One registry kept across edits, as a server keeps it.
    registry = create_default_skill_registry(None)
    yield registry
    await registry.dispose()


async def listed(registry) -> dict:
    return {skill.name: skill for skill in (await registry.snapshot(ScopeKey())).skills}


async def test_an_edited_description_is_picked_up(skills_dir, registry):
    write_skill(skills_dir, "demo", "first")
    assert (await listed(registry))["demo"].description == "first"

    write_skill(skills_dir, "demo", "second")
    assert (await listed(registry))["demo"].description == "second"


async def test_new_nested_and_removed_skills_are_seen(skills_dir, registry):
    write_skill(skills_dir, "demo", "d")
    write_skill(skills_dir, "gone", "d")
    assert sorted(await listed(registry)) == ["demo", "gone"]

    # Only the nested directory's mtime changes, not the root's.
    write_skill(skills_dir / "group", "deep", "d")
    shutil.rmtree(skills_dir / "gone")
    assert sorted(await listed(registry)) == ["deep", "demo"]


async def test_a_load_reads_the_current_body(skills_dir, registry):
    write_skill(skills_dir, "demo", "first")
    snapshot = await registry.snapshot(ScopeKey())
    assert (await registry.load(snapshot, "demo", scope=ScopeKey())).content == "body of first"

    write_skill(skills_dir, "demo", "second")
    snapshot = await registry.snapshot(ScopeKey())
    assert (await registry.load(snapshot, "demo", scope=ScopeKey())).content == "body of second"


async def test_skill_tool_declarations_are_parsed_without_loading_a_schema(skills_dir, registry):
    write_skill(skills_dir, "demo", "d", "allowed-tools: [image_gen, image_gen]\n")
    assert (await listed(registry))["demo"].allowed_tools == ("image_gen",)
