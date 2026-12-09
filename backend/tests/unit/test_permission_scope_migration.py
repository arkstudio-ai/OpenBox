"""Remembered approvals gain an execution-space kind; stored rows keep their scope."""
import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


def test_kind_column_is_added_empty_and_downgrade_drops_only_kind_scoped_grants(tmp_path):
    migration = importlib.import_module("db.migrations.versions.pg5e2c8a1f93_permission_rule_execution_space")
    engine = create_engine(f"sqlite:///{tmp_path / 'permission-scope.db'}")
    with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
        db.exec_driver_sql(
            "CREATE TABLE permission_rules (id VARCHAR(64) PRIMARY KEY, user_id VARCHAR(64) NOT NULL, "
            "project_id VARCHAR(64), permission VARCHAR(128) NOT NULL, pattern VARCHAR(512), "
            "action VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL)")
        db.exec_driver_sql("INSERT INTO permission_rules VALUES "
                           "('account', 'user', NULL, 'bash', '*', 'allow', '2026-12-01'), "
                           "('project', 'user', 'project-a', 'bash', '*', 'allow', '2026-12-08')")

        migration.upgrade()
        assert "execution_space_kind" in {column["name"] for column in inspect(db).get_columns("permission_rules")}
        assert db.execute(text("SELECT id, execution_space_kind FROM permission_rules ORDER BY id")).all() == [
            ("account", None), ("project", None)]
        db.exec_driver_sql("INSERT INTO permission_rules VALUES "
                           "('desktop', 'user', 'project-a', 'bash', '*', 'allow', '2026-12-09', 'desktop')")

        # Without the column a kind-scoped grant would answer every kind of its project.
        migration.downgrade()
        assert "execution_space_kind" not in {column["name"] for column in inspect(db).get_columns("permission_rules")}
        assert db.scalars(text("SELECT id FROM permission_rules ORDER BY id")).all() == ["account", "project"]
    engine.dispose()


async def test_desktop_startup_adds_the_kind_and_keeps_stored_grants(tmp_path, monkeypatch):
    """A desktop store from before pg5e2c8a1f93 has no Alembic; startup adds the column in place."""
    from types import SimpleNamespace

    import db.models  # noqa: F401
    import permission.permission as permission_mod
    from db.base import Base, close_engine, ensure_engine, get_db_session

    store = tmp_path / ".openbox" / "skill_jobs.db"
    store.parent.mkdir()
    legacy = create_engine(f"sqlite:///{store}")
    try:
        with legacy.begin() as db:
            Base.metadata.create_all(db)
            db.exec_driver_sql("ALTER TABLE permission_rules DROP COLUMN execution_space_kind")
            db.exec_driver_sql("INSERT INTO users (id, username, role, is_active, failed_login_count, is_deleted, "
                               "created_at, updated_at) VALUES ('default', 'default', 'admin', 1, 0, 0, "
                               "'2026-12-01', '2026-12-01')")
            db.exec_driver_sql("INSERT INTO permission_rules (id, user_id, project_id, permission, pattern, action, "
                               "created_at) VALUES ('old', 'default', NULL, 'bash', 'git *', 'allow', '2026-12-01')")
    finally:
        legacy.dispose()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(permission_mod, "_approved", {})
    monkeypatch.setattr(permission_mod, "_loaded_users", set())
    await close_engine()
    await ensure_engine(SimpleNamespace(jwt_secret=""))
    try:
        await permission_mod.load_persisted_rules("default")
        # Stored before grants carried a kind: honoured in every kind.
        assert permission_mod._rules_for("default", None, "docker") == [
            permission_mod.Rule(permission="bash", pattern="git *", action="allow")]

        async with get_db_session() as db:
            await permission_mod.record_grant_locked(
                db, "default", [permission_mod.Rule(permission="bash", pattern="ls *", action="allow")],
                None, "docker")
            await db.commit()
        async with get_db_session() as db:
            rows = (await db.execute(text(
                "SELECT id, execution_space_kind FROM permission_rules ORDER BY created_at"))).all()
    finally:
        await close_engine()
    assert [kind for _, kind in rows] == [None, "docker"]
