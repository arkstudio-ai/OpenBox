"""Explicit deletion and the reaper use exact paths on an offline test desktop."""
import asyncio
import shlex
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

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
    monkeypatch.setattr(workspace, "INTERNAL_ROOT", str(tmp_path / ".openbox"))
    monkeypatch.setattr(workspace, "SNAPSHOT_ROOT", str(tmp_path / ".openbox" / "snapshots"))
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
    store = desktop.directory(f".openbox/snapshots/{project.slug}")
    other_store = desktop.directory(".openbox/snapshots/other-files")
    unrelated = desktop.directory("other-files")

    assert await _delete(project) == {"ok": True, "directory": "deleted"}
    assert not directory.exists()
    assert not store.exists()
    assert list(desktop.staging.iterdir()) == []
    assert (unrelated / "user-file.txt").exists() and (other_store / "user-file.txt").exists()
    assert await workspace.get_project(project.id, project.user_id, project.workspace_id) is None


async def _project_with_work():
    """An account's project holding a chat, its subagent child and a schedule."""
    from db.models.cron import CronJob
    from session import session as sessions
    from tests.unit.test_assistant_foundation import accounts
    owner, _member, tenant = await accounts()
    project = await workspace.create_project(owner, tenant, "Doomed")
    chat = await sessions.create_session(user_id=owner, workspace_id=tenant, project_id=project.id,
                                         title="chat in the doomed project")
    child = await sessions.create_session(user_id=owner, workspace_id=tenant, project_id=project.id,
                                          parent_id=chat.id, title="its subagent")
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(CronJob(id=uuid4().hex, user_id=owner, workspace_id=tenant, project_id=project.id, name="daily",
                       schedule={"kind": "every", "every_ms": 60000}, task_prompt="report",
                       created_at=now, updated_at=now))
    return project, chat, child


async def test_deleting_a_project_deletes_its_sessions_and_schedules(desktop, monkeypatch):
    from db.models.cron import CronJob
    from session import session as sessions
    project, chat, child = await _project_with_work()
    desktop.directory(project.slug)
    events, aborted = [], []
    monkeypatch.setattr("bus.bus.publish", lambda event, data: events.append((event, data)))
    monkeypatch.setattr("session.status.trigger_abort", aborted.append)

    assert (await _delete(project))["directory"] == "deleted"

    owner, tenant = project.user_id, project.workspace_id
    assert await sessions.get_session_in_workspace(chat.id, tenant, user_id=owner) is None
    assert chat.id not in [row.id for row in await sessions.list_sessions(user_id=owner, workspace_id=tenant)]
    assert await sessions.search_sessions("doomed", user_id=owner, workspace_id=tenant) == []
    async with get_db_session() as db:
        from db.models.session import Session
        rows = (await db.scalars(select(Session).where(Session.project_id == project.id))).all()
        assert {row.id for row in rows} == {chat.id, child.id} and all(row.is_deleted for row in rows)
        job = await db.scalar(select(CronJob).where(CronJob.project_id == project.id))
        assert job.is_deleted and not job.enabled
    assert sorted(aborted) == sorted([chat.id, child.id])
    assert sorted(data["sessionId"] for event, data in events if event == "session.deleted") \
        == sorted([chat.id, child.id])


async def test_a_running_session_keeps_the_project_and_all_its_sessions(desktop):
    from session import session as sessions
    project, chat, child = await _project_with_work()
    directory = desktop.directory(project.slug)
    async with get_db_session() as db:
        from db.models.session import Session
        (await db.get(Session, child.id)).status = "busy"

    with pytest.raises(HTTPException) as error:
        await _delete(project)

    assert error.value.status_code == 400
    assert (directory / "user-file.txt").exists()
    assert await sessions.get_session_in_workspace(chat.id, project.workspace_id, user_id=project.user_id)
    assert await workspace.get_project(project.id, project.user_id, project.workspace_id) is not None


async def test_a_new_project_of_the_same_name_gets_its_own_directory(desktop):
    project = await workspace.create_project("owner", f"workspace-{uuid4().hex}", "Camera")
    desktop.directory(project.slug)
    desktop.directory(f".openbox/snapshots/{project.slug}")
    desktop.fail_purge = True  # The store and directory stay behind; the name must not lead back to them.
    assert (await _delete(project))["directory"] == "pending"

    again = await workspace.create_project("owner", project.workspace_id, "Camera")
    assert again.slug != project.slug and again.slug.startswith(f"{project.slug}-")
    assert workspace.SLUG_RE.fullmatch(again.slug)
    assert not (desktop.root / again.slug).exists()
    assert not (desktop.root / ".openbox" / "snapshots" / again.slug).exists()


async def test_a_store_that_cannot_be_removed_does_not_fail_the_deletion(desktop):
    project = await _project()
    desktop.directory(project.slug)
    store = desktop.directory(f".openbox/snapshots/{project.slug}")
    desktop.fail_purge = True

    assert (await _delete(project))["directory"] == "pending"
    assert (store / "user-file.txt").exists()


async def test_deleting_a_project_with_a_shared_directory_keeps_other_projects_files(desktop):
    project = await _project()
    peer = await _project(project.workspace_id, owner="peer")
    directory = desktop.directory(project.slug)
    store = desktop.directory(f".openbox/snapshots/{project.slug}")

    assert (await _delete(project))["directory"] == "shared"
    assert (directory / "user-file.txt").exists() and (store / "user-file.txt").exists()
    assert desktop.commands == []
    assert (await _delete(peer))["directory"] == "deleted"
    assert not directory.exists()


async def test_a_shared_desktop_protects_a_same_slug_project_in_another_workspace(desktop, monkeypatch):
    config = get_config()
    monkeypatch.setattr(config, "sandbox_provider", "wuying")
    monkeypatch.setattr(config, "wuying_routing", "shared")
    # One desktop serves every workspace: other tests' deleted "camera" projects reserve that name here.
    slug = f"camera-{uuid4().hex[:8]}"
    project = await _project(slug=slug)
    await _project(slug=slug)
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
    # A new project no longer gets a deleted project's slug; one made before it was reserved still may.
    with pytest.raises(workspace.ProjectError):
        await _project(project.workspace_id, owner="peer")
    async with get_db_session() as db:
        replacement = Project(id=uuid4().hex, user_id="peer", workspace_id=project.workspace_id, name="camera",
                              slug=project.slug, created_at=datetime.now(timezone.utc),
                              updated_at=datetime.now(timezone.utc))
        db.add(replacement)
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
