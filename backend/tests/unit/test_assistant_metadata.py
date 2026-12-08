"""The assistant composer reads skill metadata without provisioning or restoring a desktop."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

from api.metadata import list_skills


def write_workflow(root, name, description, policy=""):
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{policy}---\nINSTRUCTIONS:{name}")


async def test_passive_skill_catalogue_only_lists_workflows_its_loader_can_read(tmp_path, monkeypatch):
    from assistant import service
    from sandbox.manager import sandbox_manager
    from skill import user_library
    from skill.provider import ScopeKey, skill_registry_for
    from skill.skill_tool import invocation_snapshot, load_selected_skill
    from tool.framework.tool import ToolContext

    session = SimpleNamespace(project_id="fixed-project")
    monkeypatch.setattr(service, "get_main_session", AsyncMock(return_value=session))
    monkeypatch.setattr("project.workspace.workdir_for_session", AsyncMock(return_value=str(tmp_path)))
    desktop = AsyncMock(side_effect=AssertionError("Passive picker must not acquire a desktop"))
    monkeypatch.setattr(sandbox_manager, "get_client", desktop)
    monkeypatch.setattr(sandbox_manager, "get_client_any", desktop)
    library = AsyncMock(return_value=[{"name": "desktop-only", "restore_available": True}])
    monkeypatch.setattr(user_library, "list_owned_skills", library)
    roots = tmp_path / ".agents" / "skills"
    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), (roots,)))
    write_workflow(roots, "guide", "Manual workflow", "disable-model-invocation: true\n")
    write_workflow(roots, "background", "Autonomous workflow", "user-invocable: false\n")
    rows = await list_skills({"user_id": "owner", "workspace_id": "workspace"}, surface="assistant")
    assert rows == [{"name": "guide", "description": "Manual workflow", "model_invocable": False}]
    ctx = ToolContext(user_id="owner", project_id=session.project_id, workdir=str(tmp_path))
    registry = skill_registry_for(None)
    snapshot = await invocation_snapshot(registry, ScopeKey(user_id=ctx.user_id, project_id=ctx.project_id,
                                                           workdir=ctx.workdir))
    body = await load_selected_skill(rows[0]["name"], ctx, registry, snapshot, surface="user")
    assert "INSTRUCTIONS:guide" in body.content
    assert snapshot.selection("desktop-only") is None
    library.assert_not_awaited()
    desktop.assert_not_awaited()


async def test_workspace_mention_excludes_disabled_winners_and_keeps_management_rows(tmp_path, monkeypatch):
    from sandbox.manager import sandbox_manager
    from skill import skill, user_library

    desktop = SimpleNamespace(list_skills=AsyncMock(return_value=[
        {"name": "reserved", "source": "container"},
        {"name": "manual", "description": "Private workflow", "source": "container",
         "content": "---\ndisable-model-invocation: true\n---\nPRIVATE"},
        {"name": "background", "source": "builtin", "user-invocable": False},
    ]))
    monkeypatch.setattr(sandbox_manager, "get_client_any", AsyncMock(return_value=desktop))
    monkeypatch.setattr(user_library, "list_owned_skills", AsyncMock(return_value=[]))
    monkeypatch.setattr(user_library, "annotate_installed_skills", AsyncMock(side_effect=lambda _, rows, __: rows))
    # The workspace management view still owns a process-local host scan cache.
    # Keep this temporary checkout out of subsequent real-checkout tests.
    monkeypatch.setattr(skill, "_skills", {})
    monkeypatch.setattr(skill, "_loaded", False)
    monkeypatch.setattr(skill, "_fingerprint", ())
    monkeypatch.setattr(skill, "_last_check", 0)
    root = tmp_path / "builtin"
    write_workflow(root, "reserved", "Host winner", "user-invocable: false\n")
    monkeypatch.setattr(skill, "_skill_dirs", lambda: [tmp_path/"global1", tmp_path/"global2", root])
    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), (root,)))
    user = {"user_id": "owner"}
    assert await list_skills(user, surface="mention") == [
        {"name": "manual", "description": "Private workflow", "model_invocable": False}]
    assert {row["name"] for row in await list_skills(user)} == {"reserved", "manual", "background"}


async def test_session_picker_uses_the_authenticated_session(tmp_path, monkeypatch):
    from api import sessions
    from project import workspace
    from sandbox.manager import sandbox_manager
    from skill import user_library

    # The session's workdir is in its sandbox, so only the backend's own
    # directories supply host rows; a same-path host directory adds nothing.
    stray = tmp_path / ".agents" / "skills" / "workdir-copy"
    stray.mkdir(parents=True)
    (stray / "SKILL.md").write_text("---\nname: workdir-copy\ndescription: not mine\n---\nBODY")
    root = tmp_path / "checkout" / "only-in-checkout"
    root.mkdir(parents=True)
    (root / "SKILL.md").write_text("---\nname: only-in-checkout\ndescription: select me\ndisable-model-invocation: true\n---\nBODY")
    session = SimpleNamespace(project_id="project")
    user = {"user_id": "owner", "workspace_id": "workspace"}
    owned = AsyncMock(return_value=session)
    monkeypatch.setattr(sessions, "_require_session_owned", owned)
    monkeypatch.setattr(workspace, "workdir_for_session", AsyncMock(return_value=str(tmp_path)))
    session_client = AsyncMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(sandbox_manager, "get_client", session_client)
    monkeypatch.setattr(user_library, "list_owned_skills", AsyncMock(return_value=[]))
    monkeypatch.setattr(user_library, "annotate_installed_skills", AsyncMock(side_effect=lambda _, rows, __: rows))
    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), (root.parent,)))
    assert await list_skills(user, surface="mention", session_id="chat") == [
        {"name": "only-in-checkout", "description": "select me", "model_invocable": False}]
    owned.assert_awaited_once_with("chat", user)
    session_client.assert_awaited_once_with("chat", user_id="owner", prepare=False)
