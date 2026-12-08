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
