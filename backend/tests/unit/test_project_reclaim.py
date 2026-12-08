"""Explicit deletion and the reaper use exact paths on an offline test desktop."""
import asyncio
import shlex
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from api import projects
from core.config import get_config
from cron.reaper import _sweep_workspace
from db.base import get_db_session
from db.models.project import Project
from project import reclaim, workspace
from sandbox import sandbox_manager
from sandbox.manager import SandboxManager


class TestDesktop:
    __test__ = False

    def __init__(self, root: Path, mv: str, stat: str):
        self.root = root
        self.staging = root / ".openbox" / "project-deletions"
        self.mv = mv
        self.stat = stat
        self.fail_purge = False
        self.commands = []

    def directory(self, slug):
        directory = self.root / slug
        directory.mkdir(parents=True)
        (directory / "user-file.txt").write_text("project data")
        return directory

    async def execute(self, command, **_kwargs):
        self.commands.append(command)
        if self.fail_purge and "rm -rf" in command:
            return SimpleNamespace(exit_code=1, stdout="")
        command = command.replace("mv -T --", f"{shlex.quote(self.mv)} -T --")
        command = command.replace("stat -c", f"{shlex.quote(self.stat)} -c")
        process = await asyncio.create_subprocess_shell(
            command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode(), stderr=stderr.decode())


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    mv = shutil.which("gmv" if sys.platform == "darwin" else "mv")
    stat = shutil.which("gstat" if sys.platform == "darwin" else "stat")
    if not mv or not stat:
        pytest.skip("GNU coreutils are required to exercise the Linux desktop commands")
    runtime = TestDesktop(tmp_path, mv, stat)
    monkeypatch.setattr(workspace, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(reclaim, "INTERNAL_ROOT", str(tmp_path / ".openbox"))
    monkeypatch.setattr(reclaim, "DELETION_ROOT", str(runtime.staging))
    monkeypatch.setattr(sandbox_manager, "get_client_any", AsyncMock(return_value=runtime))
    return runtime


async def _project(tenant=None, owner="owner", slug="camera"):
    tenant = tenant or f"workspace-{uuid4().hex}"
    return await workspace.create_project(owner, tenant, slug, slug=slug)


async def _delete(project):
    return await projects.delete_project(project.id, {
        "user_id": project.user_id, "workspace_id": project.workspace_id,
    }, permanent=True)


async def test_old_client_cannot_permanently_remove_a_directory(desktop):
    project = await _project()
    directory = desktop.directory(project.slug)
    with pytest.raises(projects.HTTPException) as error:
        await projects.delete_project(project.id, {"user_id": project.user_id, "workspace_id": project.workspace_id})
    assert error.value.status_code == 409
    assert (directory / "user-file.txt").exists()


async def test_explicit_delete_removes_the_exclusive_directory(desktop):
    project = await _project()
    directory = desktop.directory(project.slug)
    unrelated = desktop.directory("other-files")

    assert await _delete(project) == {"ok": True, "directory": "deleted"}
    assert not directory.exists()
    assert list(desktop.staging.iterdir()) == []
    assert (unrelated / "user-file.txt").exists()
    assert await workspace.get_project(project.id, project.user_id, project.workspace_id) is None


async def test_deleting_a_project_with_a_shared_directory_keeps_other_projects_files(desktop):
    project = await _project()
    peer = await _project(project.workspace_id, owner="peer")
    directory = desktop.directory(project.slug)

    assert (await _delete(project))["directory"] == "shared"
    assert (directory / "user-file.txt").exists()
    assert desktop.commands == []
    assert (await _delete(peer))["directory"] == "deleted"
    assert not directory.exists()


async def test_a_shared_desktop_protects_a_same_slug_project_in_another_workspace(desktop, monkeypatch):
    config = get_config()
    monkeypatch.setattr(config, "sandbox_provider", "wuying")
    monkeypatch.setattr(config, "wuying_routing", "shared")
    project = await _project()
    await _project()
    directory = desktop.directory(project.slug)

    assert (await _delete(project))["directory"] == "shared"
    assert (directory / "user-file.txt").exists()


async def test_a_legacy_project_cannot_delete_the_platform_upload_directory(desktop):
    project = await _project()
    async with get_db_session() as db:
        (await db.get(Project, project.id)).slug = "uploads"
    uploads = desktop.directory("uploads")

    assert (await _delete(project))["directory"] == "shared"
    assert (uploads / "user-file.txt").exists()
    assert desktop.commands == []


async def test_reaper_finishes_the_staged_deletion_without_touching_a_reused_slug(desktop, monkeypatch):
    project = await _project()
    desktop.directory(project.slug)
    desktop.fail_purge = True
    assert (await _delete(project))["directory"] == "pending"
    staged, = desktop.staging.glob(f"{project.id}.*")
    assert (staged / "user-file.txt").exists()
    replacement = await _project(project.workspace_id, owner="peer")
    replacement_path = desktop.directory(replacement.slug)
    legacy_trash = desktop.directory(".openbox/trash/old-project")

    desktop.fail_purge = False
    monkeypatch.setattr(sandbox_manager, "get_workspace_clients",
                        AsyncMock(return_value=[(project.workspace_id, desktop)]))
    await _sweep_workspace()

    assert not staged.exists()
    assert (replacement_path / "user-file.txt").exists()
    assert (legacy_trash / "user-file.txt").exists()


async def test_reaper_requires_a_committed_deletion_from_the_routed_workspace(desktop):
    live = await _project()
    foreign = await _project()
    async with get_db_session() as db:
        (await db.get(Project, foreign.id)).is_deleted = True
    staged = []
    for project_id in [live.id, foreign.id, "unknown"]:
        directory = desktop.directory(project_id)
        name = await reclaim.detach(desktop, project_id, str(directory))
        staged.append(desktop.staging / name)

    await reclaim.reclaim(desktop, live.workspace_id)

    assert all((path / "user-file.txt").exists() for path in staged)
    assert all("rm -rf" not in command for command in desktop.commands)


async def test_reaper_never_deletes_a_replacement_at_the_staging_path(desktop):
    project = await _project()
    desktop.directory(project.slug)
    desktop.fail_purge = True
    assert (await _delete(project))["directory"] == "pending"
    staged, = desktop.staging.glob(f"{project.id}.*")
    original = staged.rename(desktop.root / "original")
    replacement = desktop.directory(f".openbox/project-deletions/{staged.name}")

    desktop.fail_purge = False
    await reclaim.reclaim(desktop, project.workspace_id)

    assert (original / "user-file.txt").exists()
    assert (replacement / "user-file.txt").exists()


async def test_an_unavailable_or_unsafe_directory_does_not_delete_the_project(desktop):
    project = await _project()
    original = desktop.directory("original")
    (desktop.root / project.slug).symlink_to(original, target_is_directory=True)

    with pytest.raises(HTTPException) as error:
        await _delete(project)

    assert error.value.status_code == 503
    assert (original / "user-file.txt").exists()
    assert await workspace.get_project(project.id, project.user_id, project.workspace_id) is not None


async def test_a_previous_detach_can_be_retried_by_the_same_project(desktop):
    project = await _project()
    directory = desktop.directory(project.slug)
    staged_name = await reclaim.detach(desktop, project.id, str(directory))
    assert staged_name is not None

    assert (await _delete(project))["directory"] == "deleted"
    assert not (desktop.staging / staged_name).exists()


async def test_connected_workspace_clients_reject_mismatched_routes():
    manager = SandboxManager()
    clients = {key: SimpleNamespace(workspace_id=owner)
               for key, owner in {"a": "a", "b": None, "bad": "elsewhere", "missing": "missing"}.items()}
    manager._clients.update({key: {"u-member": client} for key, client in clients.items()})
    manager._project_map.update({key: SimpleNamespace(user_id=key) for key in ["a", "b", "bad"]})

    assert await manager.get_workspace_clients() == [("a", clients["a"]), ("b", clients["b"])]
