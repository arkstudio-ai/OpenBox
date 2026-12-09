"""The creator is a validated package writer rather than raw file access."""
from pathlib import Path
import uuid

import pytest
from db.repository.user_repo import PgUserRepo
from skill.skill_manage import SkillManageArgs, SkillResource, _validation_error
from skill.skill_manage import execute
from tool.framework.tool import ToolContext
from skill.provider import ScopeKey
from skill.providers.host import HostFilesystemSkillProvider
from tests.unit.test_user_skill_library import snapshot_zip


def package(name: str = "greeting-helper") -> str:
    return f"""---
name: {name}
description: Give the user's approved greeting when they ask to be greeted.
---

# Greeting Helper

When the user asks for a greeting, answer with the configured greeting.
"""


def test_creator_accepts_a_complete_small_package():
    args = SkillManageArgs(
        action="create",
        name="greeting-helper",
        skill_md=package(),
        files=[SkillResource(path="references/examples.md", content="# Examples\n")],
    )
    assert _validation_error(args) is None


def test_creator_rejects_an_unsafe_or_mismatched_name():
    unsafe = SkillManageArgs(action="create", name="../escape", skill_md=package("../escape"))
    mismatch = SkillManageArgs(action="create", name="one", skill_md=package("two"))
    assert "lowercase" in (_validation_error(unsafe) or "")
    assert "exactly match" in (_validation_error(mismatch) or "")


@pytest.mark.asyncio
async def test_creator_skill_documents_the_management_tool():
    root = Path(__file__).parents[2] / ".openbox" / "skills"
    provider = HostFilesystemSkillProvider("checkout", 1, roots=[root])
    skills = {item.name: item for item in await provider.list(ScopeKey())}
    creator = skills["skill-creator"]
    assert creator.allowed_tools == ("skill_manage",)
    assert "natural conversation" in creator.description


@pytest.mark.asyncio
async def test_creator_tool_registers_the_private_snapshot():
    suffix = uuid.uuid4().hex[:8]
    user_id = f"skill_manage_user_{suffix}"
    name = f"greeting-helper-{suffix}"
    await PgUserRepo().create(id=user_id, username=f"creator-{suffix}", password_hash="unused")

    class Sandbox:
        async def create_skill(self, *, name, skill_md, files):
            return {
                "name": name,
                "install_dir": name,
                "description": "Give the approved greeting.",
                "files": [item["path"] for item in files],
            }

        async def download_skill_archive(self, name):
            return snapshot_zip("creator-snapshot")

    result = await execute(
        SkillManageArgs(action="create", name=name, skill_md=package(name), files=[]),
        ToolContext(user_id=user_id, sandbox=Sandbox()),
    )
    assert result.metadata["name"] == name
    assert result.metadata["publication_status"] == "unpublished"
    assert "Mine → Personal" in result.output


@pytest.mark.asyncio
async def test_creator_rolls_back_new_directory_when_snapshot_fails(monkeypatch):
    name = "rollback-helper"

    class Sandbox:
        removed: list[str] = []

        async def create_skill(self, *, name, skill_md, files):
            return {
                "name": name,
                "install_dir": name,
                "description": "Temporary package",
                "files": [],
            }

        async def download_skill_archive(self, name):
            return snapshot_zip("temporary")

        async def uninstall_skill(self, name):
            self.removed.append(name)

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("skill.user_library.upsert_personal_snapshot", unavailable)
    sandbox = Sandbox()
    result = await execute(
        SkillManageArgs(action="create", name=name, skill_md=package(name), files=[]),
        ToolContext(user_id="creator", sandbox=sandbox),
    )

    assert sandbox.removed == [name]
    assert "rolled back" in result.output
    assert "can be retried" in result.output


@pytest.mark.asyncio
async def test_export_hands_over_a_zip_without_claiming_the_package():
    """An installed copy is not proof of authorship, so export must not mint an owner row."""
    from skill.user_library import get_owned_skill

    suffix = uuid.uuid4().hex[:8]
    user_id = f"skill_export_user_{suffix}"
    name = f"store-copy-{suffix}"
    await PgUserRepo().create(id=user_id, username=f"exporter-{suffix}", password_hash="unused")

    class Sandbox:
        async def get_skill(self, requested):
            return {"name": name, "install_dir": name, "description": "Someone else's", "source": "container"}

        async def download_skill_archive(self, requested):
            return snapshot_zip("someone-elses-package")

        async def export_skill_archive(self, requested):
            assert requested == name
            return {"path": f"/workspace/exports/{name}.zip", "filename": f"{name}.zip", "size": 321}

    result = await execute(SkillManageArgs(action="export", name=name), ToolContext(user_id=user_id, sandbox=Sandbox()))

    assert result.metadata == {"name": name, "path": f"/workspace/exports/{name}.zip", "size": 321}
    assert "share_file" in result.output
    assert await get_owned_skill(user_id, name) is None
