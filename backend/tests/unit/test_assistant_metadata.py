"""The assistant composer reads skill metadata without provisioning or restoring a desktop."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

from api.metadata import list_skills


async def test_passive_skill_catalogue_never_discovers_or_restores_container(monkeypatch):
    from sandbox.manager import sandbox_manager
    from skill import skill, user_library
    desktop = AsyncMock(side_effect=AssertionError("A passive catalogue must not touch the desktop"))
    monkeypatch.setattr(sandbox_manager, "get_client_any", desktop)
    owned = AsyncMock(return_value=[{"name": "private", "description": "Owner summary", "archive_data": b"private bytes",
                                     "install_dir": "/private/path", "restore_available": True, "model_invocable": False},
                                    {"name": "background", "user_invocable": False}])
    monkeypatch.setattr(user_library, "list_owned_skills", owned)
    monkeypatch.setattr(skill, "list_skills", AsyncMock(return_value=[
        SimpleNamespace(name="host", description="Platform summary"),
        SimpleNamespace(name="private", description="Overridden by owner"),
        SimpleNamespace(name="background", description="Shadowed operator copy"),
    ]))
    result = await list_skills({"user_id": "owner", "workspace_id": "workspace"}, surface="assistant")
    assert result == [{"name": "host", "description": "Platform summary", "model_invocable": True},
                      {"name": "private", "description": "Owner summary", "model_invocable": False}]
    owned.assert_awaited_once_with("owner", "workspace")
    desktop.assert_not_awaited()


async def test_workspace_mention_excludes_disabled_winners_and_keeps_management_rows(monkeypatch):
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
    monkeypatch.setattr(skill, "list_skills", AsyncMock(return_value=[
        SimpleNamespace(name="reserved", description="Host winner", source="project", user_invocable=False)
    ]))
    user = {"user_id": "owner"}
    assert await list_skills(user, surface="mention") == [
        {"name": "manual", "description": "Private workflow", "model_invocable": False}]
    assert {row["name"] for row in await list_skills(user)} == {"reserved", "manual", "background"}


async def test_session_picker_uses_the_authenticated_session_project_directory(tmp_path, monkeypatch):
    from api import sessions
    from project import workspace
    from sandbox.manager import sandbox_manager
    from skill import skill, user_library

    root = tmp_path / ".agents" / "skills" / "only-in-project"
    root.mkdir(parents=True)
    (root / "SKILL.md").write_text("---\nname: only-in-project\ndescription: select me\ndisable-model-invocation: true\n---\nBODY")
    session = SimpleNamespace(project_id="project")
    user = {"user_id": "owner", "workspace_id": "workspace"}
    owned = AsyncMock(return_value=session)
    monkeypatch.setattr(sessions, "_require_session_owned", owned)
    monkeypatch.setattr(workspace, "workdir_for_session", AsyncMock(return_value=str(tmp_path)))
    monkeypatch.setattr(sandbox_manager, "get_client_any", AsyncMock(return_value=None))
    monkeypatch.setattr(user_library, "list_owned_skills", AsyncMock(return_value=[]))
    monkeypatch.setattr(user_library, "annotate_installed_skills", AsyncMock(side_effect=lambda _, rows, __: rows))
    monkeypatch.setattr(skill, "_skill_dirs", lambda: [])
    assert await list_skills(user, surface="mention", session_id="chat") == [
        {"name": "only-in-project", "description": "select me", "model_invocable": False}]
    owned.assert_awaited_once_with("chat", user)
