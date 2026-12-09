"""SQLAlchemy async engine, session factory, and base model."""

import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

import sqlalchemy as sa
from sqlalchemy import TypeDecorator, Text
from sqlalchemy.dialects.postgresql import JSONB as PG_JSONB
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
    AsyncEngine,
)
from sqlalchemy.orm import DeclarativeBase, MappedAsDataclass

from core.log import create_logger

log = create_logger("db")

# ---------------------------------------------------------------------------
# Cross-database JSONB type
# ---------------------------------------------------------------------------


class JSONType(TypeDecorator):
    """JSONB on PostgreSQL, JSON-as-TEXT on SQLite / others."""

    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(PG_JSONB())
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value, dialect):
        if value is not None and dialect.name != "postgresql":
            return json.dumps(value, ensure_ascii=False)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and isinstance(value, str):
            return json.loads(value)
        return value


# ---------------------------------------------------------------------------
# Declarative base
# ---------------------------------------------------------------------------


class Base(DeclarativeBase):
    """Base class for all ORM models."""

    type_annotation_map = {
        dict: JSONType,
        datetime: sa.DateTime(timezone=True),
    }


# ---------------------------------------------------------------------------
# Engine & session factory (module-level singletons, lazily initialized)
# ---------------------------------------------------------------------------

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def init_engine(
    database_url: str, pool_size: int = 10, pool_overflow: int = 20
) -> AsyncEngine:
    """Create and store the async engine singleton."""
    global _engine, _session_factory

    connect_args = {}
    # SQLite doesn't support pool_size / pool_overflow
    if "sqlite" in database_url:
        _engine = create_async_engine(database_url, echo=False)
    else:
        _engine = create_async_engine(
            database_url,
            pool_size=pool_size,
            max_overflow=pool_overflow,
            echo=False,
        )

    from core.timing import attach_sql_timing
    attach_sql_timing(_engine)
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
    log.info(
        f"Database engine initialized: {database_url.split('@')[-1] if '@' in database_url else database_url}"
    )
    return _engine


async def ensure_engine(config: Any) -> AsyncEngine:
    """Initialize the shared application database once.

    Authenticated deployments use the configured PostgreSQL database, which
    the infrastructure bootstrap normally initializes first. Desktop mode has
    no registration/bootstrap process, so it keeps using the historical
    ``.openbox/skill_jobs.db`` path for compatibility with existing sessions
    and projects. The filename is legacy; the database is now the general
    application store.
    """
    if _engine is not None:
        return _engine
    if config.jwt_secret:
        return init_engine(
            config.database_url,
            config.db_pool_size,
            config.db_pool_overflow,
        )

    data_dir = Path.cwd() / ".openbox"
    data_dir.mkdir(parents=True, exist_ok=True)
    database_path = data_dir / "skill_jobs.db"
    engine = init_engine(f"sqlite+aiosqlite:///{database_path}")
    import db.models  # noqa: F401

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.run_sync(_upgrade_desktop_billing_columns)
        await connection.run_sync(_upgrade_desktop_billing_meters)
        await connection.run_sync(_upgrade_desktop_video_denomination)
        await connection.run_sync(_upgrade_desktop_autopilot_budgets)
        await connection.run_sync(_upgrade_desktop_skill_store_columns)
        await connection.run_sync(_upgrade_desktop_trajectory_columns)
        await connection.run_sync(_retire_desktop_trajectory_tables)
        await connection.run_sync(_import_media_template_links)
        await connection.run_sync(_index_desktop_metadata_sync)
        await connection.run_sync(_upgrade_desktop_message_center_columns)
        await connection.run_sync(_upgrade_desktop_memory_columns)
        await connection.run_sync(_upgrade_desktop_assistant_columns)
        await connection.run_sync(_upgrade_desktop_media_admission)
        await connection.run_sync(_ensure_single_user_legacy_tables)
        await connection.run_sync(_seed_single_user_scope)
        from agent.schema import _upgrade_sqlite_subagent_schema

        await connection.run_sync(_upgrade_sqlite_subagent_schema)
        # The retired V1 validation cache left triggers behind on some databases.
        await connection.run_sync(_drop_assistant_evidence_triggers)
    log.info(f"Single-user application database at {database_path}")
    return engine


def _upgrade_desktop_assistant_columns(connection) -> None:
    """Preserve old workspace audiences and unknown input authorship on desktop."""
    additions = {
        "media_template_editions": {"video_spec": "TEXT", "source_workflow": "TEXT"},
        "image_charge_reservations": {"credits_per_cny": "NUMERIC(16,0) NOT NULL DEFAULT 1"},
        "billing_refunds": {"provider_confirmed_at": "DATETIME"},
        "messages": {"gpt_quota_admitted_at": "DATETIME"},
        "question_checkpoints": {"detached": "BOOLEAN NOT NULL DEFAULT 0"},
        "file_assets": {"description": "TEXT NOT NULL DEFAULT ''", "description_updated_at": "DATETIME",
                        "description_state": "VARCHAR(16) NOT NULL DEFAULT 'none'",
                        "description_attempts": "INTEGER NOT NULL DEFAULT 0", "description_lease_until": "DATETIME",
                        "watermark": "JSON"},
        "sessions": {
            "visibility": "VARCHAR(16) NOT NULL DEFAULT 'workspace'",
            "memory_policy": "VARCHAR(32) NOT NULL DEFAULT 'standard'",
            "light_production": "TEXT",
        },
        "agent_inbox_items": {
            "origin": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
            "origin_ref": "TEXT NOT NULL DEFAULT '{}'",
        },
        "assistant_tasks": {
            "continuation_policy": "TEXT",
            "superseded_by_task_id": "VARCHAR(64)",
        },
        "assistant_task_results": {
            "summary": "TEXT",
        },
        "external_effects": {
            "resource_id": "VARCHAR(64) REFERENCES resource_control_leases(id)",
            "resource_epoch": "INTEGER",
            "resource_owner_kind": "VARCHAR(16)",
            "resource_owner_id": "VARCHAR(64)",
        },
        "resource_control_leases": {
            "remote_journal_id": "VARCHAR(32) CHECK (remote_journal_id IS NULL OR length(remote_journal_id) = 32)",
            "remote_status": "TEXT",
        },
        "cron_jobs": {
            "assistant_session_id": "VARCHAR(64) REFERENCES sessions(id)",
            "assistant_command_id": "VARCHAR(64) REFERENCES assistant_commands(id)",
            "revision": "INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0)",
        },
        "cron_runs": {
            "assistant_task_id": "VARCHAR(64) REFERENCES assistant_tasks(id)",
            "assistant_submission_id": "VARCHAR(64) REFERENCES assistant_task_submissions(id)",
            "assistant_configuration_id": "VARCHAR(64) REFERENCES assistant_commands(id)",
            "assistant_result_id": "VARCHAR(64) REFERENCES assistant_task_results(id)",
            "assistant_slot": "VARCHAR(64)",
        },
    }
    for table, fields in additions.items():
        if not sa.inspect(connection).has_table(table):
            continue
        columns = {column["name"] for column in sa.inspect(connection).get_columns(table)}
        for name, ddl in fields.items():
            if name not in columns:
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_sessions_active_assistant "
        "ON sessions (user_id, workspace_id) WHERE kind = 'assistant' AND is_deleted = 0"
    )
    if sa.inspect(connection).has_table("file_assets"):
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_file_assets_description_work "
                                   "ON file_assets (description_state, description_lease_until)")
    if sa.inspect(connection).has_table("assistant_commands"):
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_assistant_request_decision "
            "ON assistant_commands (target_type, target_id) WHERE action = 'request_reply'"
        )
    if sa.inspect(connection).has_table("cron_runs"):
        for name, fields, predicate in (
            ("uq_cron_assistant_task", "assistant_task_id", "1"),
            ("uq_cron_assistant_submission", "assistant_submission_id", "1"),
            ("uq_cron_assistant_slot", "job_id, assistant_slot", "1"),
            ("uq_cron_assistant_active", "job_id", "assistant_task_id IS NOT NULL AND ended_at IS NULL"),
        ):
            connection.exec_driver_sql(f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON cron_runs ({fields}) WHERE {predicate}")
    for table, shape in (
        ("cron_jobs", "(NEW.assistant_session_id IS NULL) = (NEW.assistant_command_id IS NULL)"),
        ("cron_runs", "(NEW.assistant_task_id IS NULL AND NEW.assistant_submission_id IS NULL AND NEW.assistant_configuration_id IS NULL AND NEW.assistant_slot IS NULL) OR (NEW.assistant_task_id IS NOT NULL AND NEW.assistant_submission_id IS NOT NULL AND NEW.assistant_configuration_id IS NOT NULL AND NEW.assistant_slot IS NOT NULL)"),
    ):
        if sa.inspect(connection).has_table(table):
            for operation in ("INSERT", "UPDATE"):
                connection.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS check_{table}_assistant_{operation.lower()} "
                    f"BEFORE {operation} ON {table} WHEN NOT ({shape}) "
                    "BEGIN SELECT RAISE(ABORT, 'invalid assistant schedule binding'); END")
    if sa.inspect(connection).has_table("external_effects"):
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_external_effect_resource "
            "ON external_effects (resource_id, resource_epoch, state)"
        )
        # SQLite cannot add a composite CHECK without rebuilding the effect
        # journal. Preserve existing evidence and enforce the same all-or-none
        # binding on both new records and changes to historical records.
        fence_shape = (
            "(NEW.resource_id IS NULL AND NEW.resource_epoch IS NULL "
            "AND NEW.resource_owner_kind IS NULL AND NEW.resource_owner_id IS NULL) OR "
            "(NEW.resource_id IS NOT NULL AND NEW.resource_epoch IS NOT NULL "
            "AND NEW.resource_epoch > 0 AND NEW.resource_owner_kind IS NOT NULL "
            "AND NEW.resource_owner_kind IN ('automation', 'human') "
            "AND NEW.resource_owner_id IS NOT NULL)"
        )
        for operation in ("INSERT", "UPDATE"):
            connection.exec_driver_sql(
                f"CREATE TRIGGER IF NOT EXISTS check_effect_resource_{operation.lower()} "
                f"BEFORE {operation} ON external_effects WHEN NOT ({fence_shape}) "
                "BEGIN SELECT RAISE(ABORT, 'invalid resource control fence'); END"
            )


def _upgrade_desktop_trajectory_columns(connection) -> None:
    """Keep existing desktop databases compatible with durable trace contexts."""
    inspector = sa.inspect(connection)
    tables = set(inspector.get_table_names())
    for table in ("session_executions", "cron_runs"):
        if table not in tables:
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "trace_context" not in columns:
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN trace_context TEXT")


def _upgrade_desktop_memory_columns(connection) -> None:
    """Add authority columns to existing desktop stores, preserving legacy IDs.

    The authoritative rows stay intact. Legacy candidates are explicitly
    marked rather than silently promoted; historical deprecations receive
    suppression tombstones before retrieval can use the database.
    """
    if connection.dialect.name != "sqlite":
        return
    columns = {column["name"] for column in sa.inspect(connection).get_columns("user_memories")}
    legacy = "revision" not in columns
    additions = {
        "revision": "INTEGER NOT NULL DEFAULT 1", "visibility": "VARCHAR(16) NOT NULL DEFAULT 'PERSONAL'",
        "confirmation_status": "VARCHAR(24) NOT NULL DEFAULT 'PENDING'", "confirmation_actor_id": "VARCHAR(64)",
        "fact_key": "VARCHAR(255)", "fact_identity": "VARCHAR(64)", "content_hash": "VARCHAR(64)",
        "occurred_at": "DATETIME", "recorded_at": "DATETIME", "valid_from": "DATETIME", "valid_to": "DATETIME",
        "deleted_at": "DATETIME", "supersedes_id": "VARCHAR(64)", "policy_version": "VARCHAR(32) NOT NULL DEFAULT 'personal-v1'",
        "acl_epoch": "INTEGER NOT NULL DEFAULT 1",
    }
    for name, ddl in additions.items():
        if name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE user_memories ADD COLUMN {name} {ddl}")
    connection.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_user_memories_fact_identity ON user_memories (fact_identity)")
    connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_user_memories_authority ON user_memories (user_id, workspace_id, project_id, status, confirmation_status)")
    if legacy:
        connection.exec_driver_sql("UPDATE user_memories SET confirmation_status = CASE WHEN status = 'CANDIDATE' THEN 'LEGACY_CANDIDATE' WHEN status = 'ACTIVE' AND owner IN ('USER_CONFIRMED', 'OPERATOR_CONFIRMED') THEN 'CONFIRMED' ELSE 'PENDING' END, recorded_at = created_at, deleted_at = CASE WHEN status = 'DEPRECATED' THEN updated_at ELSE NULL END")
        connection.exec_driver_sql("INSERT INTO memory_revisions (id, memory_id, revision, user_id, workspace_id, project_id, value, status, confirmation_status, reason, created_at) SELECT id, id, 1, user_id, workspace_id, project_id, value, status, confirmation_status, 'legacy_import', created_at FROM user_memories")
        from memory.service import content_hash
        from db.models.memory import UserMemory
        from db.models.memory_v2 import MemoryTombstone
        rows = connection.execute(sa.select(UserMemory.__table__)).mappings()
        for row in rows:
            digest = content_hash((row["value"] or {}).get("summary", ""))
            connection.execute(sa.update(UserMemory.__table__).where(UserMemory.id == row["id"]).values(content_hash=digest))
            if row["status"] == "DEPRECATED":
                connection.execute(MemoryTombstone.__table__.insert().values(id=row["id"], object_kind="memory", object_id=row["id"],
                    revision=1, user_id=row["user_id"], workspace_id=row["workspace_id"], project_id=row["project_id"], content_hash=digest,
                    scope="FACT", purge_status="PENDING", deleted_at=row["updated_at"]))


#: Retired business trajectory tables and the legacy_trajectory_* names an earlier
#: revision of migration d3b5f7a9c1e2 gave them. Old recordings are not kept, so both
#: are dropped; children come before session_trajectories (SQLite has no CASCADE).
RETIRED_TRAJECTORY_TABLES = (
    "trajectory_exports", "legacy_trajectory_exports",
    "trajectory_checkpoints", "legacy_trajectory_checkpoints",
    "trajectory_session_summaries", "legacy_trajectory_session_summaries",
    "trajectory_records", "legacy_trajectory_records",
    "trajectory_payloads", "legacy_trajectory_payloads",
    "trajectory_events", "legacy_trajectory_events",
    "session_trajectories", "legacy_trajectory_sessions",
)


def _retire_desktop_trajectory_tables(connection) -> None:
    """Drop the retired trajectory tables the way migration d3b5f7a9c1e2 does.

    Desktop databases never run Alembic. Trajectory data now lives in the
    trace database and old recordings are not kept.
    """
    tables = set(sa.inspect(connection).get_table_names())
    for table in RETIRED_TRAJECTORY_TABLES:
        if table in tables:
            connection.exec_driver_sql(f'DROP TABLE "{table}"')


#: The metadata sync cursor indexes of migration e5c7a9b1d3f4.
_METADATA_SYNC_INDEXES = (
    ("ix_sessions_updated_id", "sessions"),
    ("ix_users_updated_id", "users"),
    ("ix_workspaces_updated_id", "workspaces"),
)


def _index_desktop_metadata_sync(connection) -> None:
    """create_all adds indexes only to new tables; existing desktop tables get them here."""
    tables = set(sa.inspect(connection).get_table_names())
    for name, table in _METADATA_SYNC_INDEXES:
        if table in tables:
            connection.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {name} ON {table} (updated_at, id)")
    for table, column, index in (("video_jobs", "output_asset_id", "ix_video_jobs_output_asset"),
                                 ("image_gen_cache", "asset_id", "ix_image_gen_cache_asset_id")):
        if table in tables:
            connection.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {index} ON {table} ({column})")


def _import_media_template_links(connection) -> None:
    for column, table in (("example_id", "light_examples"), ("video_edition_id", "video_template_editions")):
        connection.exec_driver_sql(
            f"INSERT OR IGNORE INTO media_template_imports (id, {column}) SELECT id, id FROM {table}"
        )


def _upgrade_desktop_billing_columns(connection) -> None:
    """Desktop SQLite uses create_all, which cannot add columns to old orders."""
    columns = {column["name"] for column in sa.inspect(connection).get_columns("payment_orders")}
    if "kind" not in columns:
        connection.exec_driver_sql("ALTER TABLE payment_orders ADD COLUMN kind VARCHAR(24) NOT NULL DEFAULT 'topup'")
    if "product" not in columns:
        connection.exec_driver_sql("ALTER TABLE payment_orders ADD COLUMN product TEXT")
    if "cancelled_at" not in columns:
        connection.exec_driver_sql("ALTER TABLE payment_orders ADD COLUMN cancelled_at DATETIME")
    if "cancellation_reason" not in columns:
        connection.exec_driver_sql("ALTER TABLE payment_orders ADD COLUMN cancellation_reason VARCHAR(32)")
    additions = {
        "list_price_fen": "BIGINT",
        "reseller_coupon_id": "VARCHAR(64) REFERENCES reseller_coupons(id)",
        "reseller_id": "VARCHAR(64) REFERENCES resellers(id)",
        "reseller_sales_member_id": "VARCHAR(64) REFERENCES reseller_members(id)",
        "settlement_price_fen": "BIGINT",
        "payment_fee_fen": "BIGINT",
        "invoicing_fee_fen": "BIGINT",
    }
    for name, ddl in additions.items():
        if name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE payment_orders ADD COLUMN {name} {ddl}")
    inspector = sa.inspect(connection)
    if "billing_subscriptions" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("billing_subscriptions")}
    if "id" not in columns:
        # SQLite cannot replace the primary key in place; retain every old term.
        from db.models.billing import BillingSubscription
        for index in inspector.get_indexes("billing_subscriptions"):
            connection.exec_driver_sql(f'DROP INDEX IF EXISTS "{index["name"]}"')
        connection.exec_driver_sql("ALTER TABLE billing_subscriptions RENAME TO billing_subscriptions_legacy")
        BillingSubscription.__table__.create(connection)
        connection.exec_driver_sql(
            "INSERT INTO billing_subscriptions (id, order_id, workspace_id, plan_id, cycle, plan, starts_at, ends_at) "
            "SELECT order_id, order_id, workspace_id, plan_id, cycle, plan, starts_at, ends_at FROM billing_subscriptions_legacy"
        )
        connection.exec_driver_sql("DROP TABLE billing_subscriptions_legacy")


def _upgrade_desktop_billing_meters(connection) -> None:
    """Retrofit accounts on Desktop, where startup uses create_all instead of Alembic."""
    from db.models.billing import CreditBalance

    inspector = sa.inspect(connection)
    with connection.begin_nested():
        balance_columns = {column["name"] for column in inspector.get_columns("credit_balances")}
        if "meter" not in balance_columns:
            connection.exec_driver_sql("ALTER TABLE credit_balances RENAME TO credit_balances_legacy")
            CreditBalance.__table__.create(connection)
            connection.exec_driver_sql(
                "INSERT INTO credit_balances (workspace_id, balance, updated_at) "
                "SELECT workspace_id, balance, updated_at FROM credit_balances_legacy"
            )
            connection.exec_driver_sql("DROP TABLE credit_balances_legacy")
        for table in ("credit_ledger", "usage_events"):
            columns = {column["name"] for column in inspector.get_columns(table)}
            if "meter" not in columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN meter VARCHAR(5) NOT NULL DEFAULT 'video' "
                    "CHECK (meter IN ('video', 'gpt'))"
                )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_usage_workspace_meter_created "
            "ON usage_events (workspace_id, meter, created_at)"
        )


def _upgrade_desktop_media_admission(connection) -> None:
    from importlib import import_module
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    if "media_admitted_at" not in {col["name"] for col in sa.inspect(connection).get_columns("usage_events")}:
        with Operations.context(MigrationContext.configure(connection)):
            import_module("db.migrations.versions.cb24e8a7d319_media_admission_time").upgrade()


def _upgrade_desktop_video_denomination(connection) -> None:
    """Use the same balance snapshot and denomination as a PostgreSQL rollout."""
    from importlib import import_module
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module("db.migrations.versions.rm04a1b2c3d4_video_credit_denomination")
    with connection.begin_nested(), Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()


def _upgrade_desktop_autopilot_budgets(connection) -> None:
    from importlib import import_module
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module("db.migrations.versions.rf07a1b2c3d4_autopilot_budget_units")
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()


#: Message-centre additions to ``notifications`` (migration a1c2e3b4d5f6).
#: Desktop SQLite keeps ``workspace_id NOT NULL`` from its original
#: create_all; account-level notices there fall back to the seeded workspace.
_DESKTOP_INBOX_COLUMNS = (
    ("category", "VARCHAR(16) NOT NULL DEFAULT 'system'"),
    ("link", "TEXT"),
    ("source_key", "VARCHAR(255)"),
    ("announcement_id", "VARCHAR(64)"),
    ("resolved_at", "DATETIME"),
    ("expires_at", "DATETIME"),
)


def _upgrade_desktop_message_center_columns(connection) -> None:
    """Retrofit the message centre onto a desktop database create_all cannot touch."""
    columns = {column["name"] for column in sa.inspect(connection).get_columns("notifications")}
    for name, ddl in _DESKTOP_INBOX_COLUMNS:
        if name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE notifications ADD COLUMN {name} {ddl}")
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_notifications_user_created ON notifications (user_id, created_at)"
    )
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_source ON notifications (user_id, source_key)"
    )


#: The moderated store's additions to ``user_skills``, with the same defaults
#: migration c8e0a2b4d6f1 writes.
_DESKTOP_SKILL_COLUMNS = (
    ("listing", "VARCHAR(16) NOT NULL DEFAULT 'listed'"),
    ("listing_note", "TEXT"),
    ("listing_changed_by", "VARCHAR(64)"),
    ("listing_changed_at", "DATETIME"),
    ("is_official", "BOOLEAN NOT NULL DEFAULT 0"),
    ("featured", "BOOLEAN NOT NULL DEFAULT 0"),
)


def _upgrade_desktop_skill_store_columns(connection) -> None:
    """Retrofit the skill store onto a desktop database create_all cannot touch.

    Desktop mode never runs Alembic, and ``user_skills`` / ``skill_installs``
    both shipped before the store did: every existing desktop database already
    has them in the pre-store shape, which ``create_all`` leaves exactly as it
    found them. Without this the store's first query — ``skill_installs``
    grouped by ``catalog_id`` — fails with "no such column" and takes browsing,
    publishing and installing down with it.

    This is migration c8e0a2b4d6f1 restated for the one deployment that cannot
    run it; the defaults and the backfill are deliberately identical.
    """
    inspector = sa.inspect(connection)
    tables = set(inspector.get_table_names())

    if "user_skills" in tables:
        columns = {column["name"] for column in inspector.get_columns("user_skills")}
        for name, ddl in _DESKTOP_SKILL_COLUMNS:
            if name not in columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE user_skills ADD COLUMN {name} {ddl}"
                )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_user_skills_listing_published "
            "ON user_skills (listing, published_at)"
        )

    if "skill_installs" not in tables:
        return
    installs = {
        column["name"]: column
        for column in inspector.get_columns("skill_installs")
    }
    if "kind" not in installs:
        connection.exec_driver_sql(
            "ALTER TABLE skill_installs ADD COLUMN kind VARCHAR(8) "
            "NOT NULL DEFAULT 'skill'"
        )
    if "catalog_id" not in installs:
        # Added nullable and then filled: every row that predates the store is
        # a community install, because the column its key derives from used to
        # be NOT NULL.
        connection.exec_driver_sql(
            "ALTER TABLE skill_installs ADD COLUMN catalog_id VARCHAR(96)"
        )
        connection.exec_driver_sql(
            "UPDATE skill_installs SET catalog_id = 'community:' || user_skill_id "
            "WHERE catalog_id IS NULL"
        )

    uniques = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("skill_installs")
    }
    old_shape = (
        not installs["user_skill_id"]["nullable"]
        or "uq_skill_installs_user_kind_dir" not in uniques
    )
    if not old_shape:
        return
    # SQLite can neither relax the NOT NULL that a catalogue install violates
    # (it has no ``user_skills`` row) nor widen a uniqueness key that predates
    # ``kind``. Rebuild from the model instead — the same shape the migration
    # leaves on a server, arrived at the way alembic's batch mode would.
    from db.models.skill_install import SkillInstall

    for index in inspector.get_indexes("skill_installs"):
        if index.get("name"):
            connection.exec_driver_sql(f'DROP INDEX IF EXISTS "{index["name"]}"')
    connection.exec_driver_sql(
        "ALTER TABLE skill_installs RENAME TO skill_installs_legacy"
    )
    SkillInstall.__table__.create(connection)
    connection.exec_driver_sql(
        "INSERT INTO skill_installs (id, user_id, user_skill_id, kind, catalog_id, "
        "name, install_dir, installed_at) "
        "SELECT id, user_id, user_skill_id, kind, catalog_id, name, install_dir, "
        "installed_at FROM skill_installs_legacy"
    )
    connection.exec_driver_sql("DROP TABLE skill_installs_legacy")

_SINGLE_USER_ADDITIVE_COLUMNS: dict[str, dict[str, str]] = {
    # Keep these declarations byte-for-byte compatible with Alembic revision
    # c7d9e1f3a5b7. SQLite fills every existing row with the DEFAULT value when
    # adding this NOT NULL column, which is equivalent to that revision's
    # expand/backfill/contract sequence.
    "sessions": {
        "tool_exposure_state": "TEXT NOT NULL DEFAULT '{}'",
        "variant": "VARCHAR(32)",
        "quality": "VARCHAR(16)",
        "metadata": "TEXT",
        "api_key_id": "VARCHAR(64)",
    },
    "parts": {
        "stream_seq": "INTEGER",
        "canonical_tool_id": "VARCHAR(128)",
        "wire_tool_name": "VARCHAR(128)",
        "provider_binding_digest": "VARCHAR(64)",
        "provider_dialect": "VARCHAR(64)",
    },
    "agent_inbox_items": {
        "delivery_attempts": "INTEGER NOT NULL DEFAULT 0",
        "delivery_last_error": "TEXT",
    },
    # Alembic revision rl7c4e1a9d35; _ensure_single_user_legacy_tables
    # backfills them as that revision does.
    "agent_driver_states": {
        "turn_epoch": "INTEGER",
        "run_origin": "VARCHAR(16)",
        "run_progress": "BOOLEAN NOT NULL DEFAULT 0",
    },
    # Alembic revision pg5e2c8a1f93: stored grants keep a NULL kind.
    "permission_rules": {
        "execution_space_kind": "VARCHAR(32)",
    },
}


_SAME_RUN_EXECUTION = (
    "FROM session_executions e WHERE e.session_id = agent_driver_states.session_id "
    "AND e.user_id = agent_driver_states.user_id AND e.run_id = agent_driver_states.run_id"
)
_DESKTOP_DRIVER_BACKFILL = (
    "UPDATE agent_driver_states SET "
    f"turn_epoch = (SELECT e.run_generation {_SAME_RUN_EXECUTION}), "
    f"run_origin = (SELECT e.run_origin {_SAME_RUN_EXECUTION}), "
    f"run_progress = (SELECT e.run_progress {_SAME_RUN_EXECUTION}) "
    f"WHERE phase <> 'idle' AND EXISTS (SELECT 1 {_SAME_RUN_EXECUTION})"
)


def _drop_assistant_evidence_triggers(connection):
    """Drop the V1 validation-cache triggers and epoch table if present.

    The evidence_version columns stay: SQLite cannot cheaply drop them and
    the ORM no longer maps them.
    """
    if connection.dialect.name != "sqlite":
        return
    for (name,) in connection.execute(sa.text(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'assistant_evidence_%'")).fetchall():
        connection.execute(sa.text('DROP TRIGGER "' + name.replace('"', '""') + '"'))
    connection.execute(sa.text("DROP TABLE IF EXISTS assistant_evidence_epochs"))


def _ensure_single_user_legacy_tables(connection) -> None:
    """Upgrade the persistent desktop SQLite store without Alembic.

    ``kv_store`` predates the ORM and therefore can never be created by
    ``Base.metadata.create_all()``. ``create_all`` also cannot add columns or
    indexes to an existing table, so stores created before exposure revision
    c7 need a narrow additive bridge for ``sessions`` and ``parts``. New ORM
    tables, including ``internal_parts``, are created immediately before this
    helper runs. PostgreSQL deployments continue to use Alembic exclusively.
    """
    if connection.dialect.name != "sqlite":
        return
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS kv_store ("
        "key TEXT PRIMARY KEY NOT NULL, "
        "value TEXT NOT NULL, "
        "updated_at DATETIME)"
    )

    tables = set(sa.inspect(connection).get_table_names())
    added: set[tuple[str, str]] = set()
    for table, columns in _SINGLE_USER_ADDITIVE_COLUMNS.items():
        if table not in tables:
            continue
        present = {
            column["name"] for column in sa.inspect(connection).get_columns(table)
        }
        for name, ddl_type in columns.items():
            if name not in present:
                connection.exec_driver_sql(
                    f'ALTER TABLE "{table}" ADD COLUMN "{name}" {ddl_type}'
                )
                added.add((table, name))

    if ("agent_driver_states", "turn_epoch") in added and "session_executions" in tables:
        # A run the previous desktop process left behind keeps its turn: the
        # backfill of revision rl7c4e1a9d35, restated because desktop
        # never runs Alembic.
        connection.exec_driver_sql(_DESKTOP_DRIVER_BACKFILL)
    if "session_executions" in tables:
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_session_executions_resume_due "
            "ON session_executions (resume_pending, next_attempt_at)"
        )

    if "parts" in tables:
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_parts_message_stream "
            "ON parts (message_id, stream_seq)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_parts_canonical_tool "
            "ON parts (session_id, canonical_tool_id)"
        )
    # Alembic revision ix791c1803e3, built from the model declarations.
    for table, name in (("video_jobs", "ix_video_jobs_session_status"),
                        ("memory_index_state", "ix_memory_index_state_scope"),
                        ("model_request_contents", "ix_model_request_contents_created")):
        if table in tables:
            index = next(index for index in Base.metadata.tables[table].indexes if index.name == name)
            index.create(connection, checkfirst=True)


def _seed_single_user_scope(connection) -> None:
    """Create the stable owner, workspace, and project for desktop mode."""
    from datetime import timezone

    from project.workspace import DEFAULT_NAME, DEFAULT_SLUG

    now = datetime.now(timezone.utc).isoformat()
    connection.exec_driver_sql(
        """
        INSERT OR IGNORE INTO users
            (id, username, role, is_active, failed_login_count, is_deleted,
             created_at, updated_at)
        VALUES ('default', 'default', 'admin', 1, 0, 0, ?, ?)
        """,
        (now, now),
    )
    connection.exec_driver_sql(
        """
        INSERT OR IGNORE INTO workspaces
            (id, name, owner_user_id, kind, is_deleted, created_at, updated_at)
        VALUES ('ws_default', 'Default', 'default', 'personal', 0, ?, ?)
        """,
        (now, now),
    )
    connection.exec_driver_sql(
        """
        INSERT OR IGNORE INTO workspace_members
            (workspace_id, user_id, role, status, created_at, updated_at)
        VALUES ('ws_default', 'default', 'owner', 'active', ?, ?)
        """,
        (now, now),
    )
    connection.exec_driver_sql(
        "UPDATE users SET default_workspace_id = 'ws_default' WHERE id = 'default'"
    )
    connection.exec_driver_sql(
        """
        INSERT OR IGNORE INTO projects
            (id, user_id, workspace_id, name, slug, is_deleted, created_at, updated_at)
        VALUES ('default', 'default', 'ws_default', ?, ?, 0, ?, ?)
        """,
        (DEFAULT_NAME, DEFAULT_SLUG, now, now),
    )


def get_engine() -> AsyncEngine:
    """Get the current engine (must be initialized first)."""
    if _engine is None:
        raise RuntimeError("Database engine not initialized. Call init_engine() first.")
    return _engine


# The HTTP readiness probe must cover additive columns/tables that ORM
# ``create_all`` cannot retrofit into an existing database.  Keeping this
# small, explicit list beside the engine avoids reporting a healthy service
# whose first session query will fail with UndefinedColumnError.
_READINESS_SCHEMA: dict[str, frozenset[str]] = {
    "image_charge_reservations": frozenset({"key", "workspace_id", "session_id", "first_asset_id", "check_after", "price", "credits_per_cny"}),
    "video_compose_aliases": frozenset({"user_id", "key", "job_id", "intent_hash"}),
    # Settings writes use receipts and clocks even when semantic recall is
    # disabled. Do not advertise readiness before the additive migration.
    "memory_change_clocks": frozenset({"user_id", "revision", "updated_at"}),
    "memory_write_receipts": frozenset({
        "user_id", "operation_id", "kind", "payload_hash", "state", "result",
        "source_refs", "occurred_at", "created_at",
    }),
    "memory_experiences": frozenset({
        "id", "user_id", "workspace_id", "project_id", "operation_id", "revision",
        "state", "content", "source_refs", "validation", "skill_id", "skill_hash",
        "created_at", "updated_at",
    }),
    "session_executions": frozenset({
        "session_id", "user_id", "generation", "run_id", "run_generation", "lease_until",
        "run_origin", "run_progress", "resume_pending", "resume_error", "next_attempt_at", "updated_at", "trace_context",
    }),
    "cron_runs": frozenset({"id", "trace_context"}),
    # Trajectory data lives in the trace database; the business schema keeps
    # only the identity carriers above.
    "question_checkpoints": frozenset({
        "id", "session_id", "user_id", "generation", "message_id", "part_id", "status",
        "questions", "answers", "draft", "draft_revision", "continuation", "applied",
        "created_at", "updated_at", "expires_at", "detached",
    }),
    "media_templates": frozenset({"id", "owner_id", "workspace_id", "entry_id"}),
    "media_template_editions": frozenset({"id", "template_id", "source_asset_id", "status", "scene", "video_spec", "source_workflow"}),
    "media_template_trials": frozenset({"session_id", "edition_id", "output_asset_id", "snapshot"}),
    "media_template_admin_trials": frozenset({"session_id", "edition_id", "output_asset_id", "confirmed_at"}),
    "media_template_submissions": frozenset({"edition_id", "trial_session_id"}),
    "media_template_reviews": frozenset({"id", "edition_id", "trial_session_id", "admin_trial_session_id", "reviewer_id"}),
    "media_template_imports": frozenset({"id", "example_id", "video_edition_id"}),
    "file_assets": frozenset({"id", "description", "description_updated_at", "description_state",
                             "description_attempts", "description_lease_until", "watermark"}),
    "desktop_activations": frozenset({
        "workspace_id", "request_id", "user_id", "state", "step", "attempts", "error",
        "next_run_at", "lease_owner", "lease_until", "purchase_kind", "purchase_started_at",
        "purchase_baseline", "created_at", "updated_at",
    }),
    "credit_balances": frozenset({"workspace_id", "meter", "balance", "updated_at"}),
    # Every model call asks whether its workspace is a creative team.
    "creative_team_workspaces": frozenset({"workspace_id", "granted_by", "created_at"}),
    "usage_events": frozenset({"id", "workspace_id", "meter", "message_id", "tokens", "credits", "media_admitted_at", "credits_per_cny", "status", "pricing"}),
    "credit_ledger": frozenset({"id", "workspace_id", "meter", "idempotency_key", "amount", "balance_after", "credits_per_cny"}),
    "payment_orders": frozenset({
        "id", "workspace_id", "user_id", "request_key", "provider_payment_id", "credits", "credits_per_cny",
        "status", "kind", "product", "cancelled_at", "cancellation_reason", "list_price_fen", "reseller_coupon_id",
        "reseller_id", "reseller_sales_member_id", "settlement_price_fen", "payment_fee_fen", "invoicing_fee_fen",
    }),
    "resellers": frozenset({"id", "name", "status", "contract_starts_at", "contract_ends_at", "settlement_info"}),
    "reseller_members": frozenset({"id", "reseller_id", "user_id", "role", "max_discount_bps", "status"}),
    "reseller_customers": frozenset({"id", "workspace_id", "reseller_id", "sales_member_id",
                                    "bound_at", "binding_source", "released_at"}),
    "reseller_customer_reports": frozenset({"id", "reseller_id", "sales_member_id", "phone_number",
                                           "reported_at", "expires_at"}),
    "reseller_coupons": frozenset({"id", "code", "reseller_id", "created_by_user_id", "issuer_member_id", "scope",
                                  "plan_id", "discount_bps", "valid_from", "expires_at", "status"}),
    "reseller_coupon_redemptions": frozenset({"id", "coupon_id", "order_id", "workspace_id", "redeemed_at"}),
    "billing_subscriptions": frozenset({"id", "order_id", "workspace_id", "plan_id", "cycle", "plan", "starts_at", "ends_at", "cancelled_at"}),
    "payment_order_requests": frozenset({"workspace_id", "request_key", "order_id"}),
    "billing_refunds": frozenset({"order_id", "request_id", "provider_confirmed_at", "completed_at"}),
    "reseller_commissions": frozenset({"order_id", "status"}),
    "reseller_statements": frozenset({"id", "reseller_id", "month", "total_fen"}),
    "billing_completion_deliveries": frozenset({"workspace_id", "kind", "part_id", "asset_id", "delivered_at"}),
    "sessions": frozenset({"tool_exposure_state", "quality", "metadata", "api_key_id", "light_production"}),
    "api_keys": frozenset({
        "id", "user_id", "workspace_id", "name", "key_prefix", "key_hash", "scopes",
        "policy", "rate_limit", "last_used_at", "expires_at", "revoked_at",
    }),
    "parts": frozenset({
        "stream_seq",
        "canonical_tool_id",
        "wire_tool_name",
        "provider_binding_digest",
        "provider_dialect",
    }),
    "internal_parts": frozenset({
        "id",
        "session_id",
        "message_id",
        "user_id",
        "kind",
        "capability_key_digest",
        "response_chain_id",
        "stream_seq",
        "origin_seq",
        "dedupe_key",
        "data",
        "created_at",
    }),
    "cloud_desktops": frozenset({
        "channel_kind",
        "private_ip",
        "tunnel_port",
        "tunnel_bind",
        "tunnel_pubkey",
        "tunnel_fingerprint",
        "action_api_key_hash",
        "action_api_key_ciphertext",
        "tunnel_state",
        "last_seen_at",
        "channel_error",
        "pool_state",
        "pool",
        "assigned_at",
        "released_at",
        "spec",
        "golden_image_id",
        "last_snapshot_at",
    }),
    "fleet_snapshots": frozenset({"id", "taken_at", "source", "ok", "payload", "error"}),
    "fleet_alerts": frozenset({
        "id", "rule", "severity", "resource_type", "resource_id", "message",
        "detail", "first_seen_at", "last_seen_at", "resolved_at", "acked_by",
        "acked_at", "muted_until",
    }),
    "pool_purchases": frozenset({
        "id", "desktop_id", "unit_price", "currency", "quantity", "request_id",
        "status", "created_by", "created_at", "error",
    }),
    "desktop_events": frozenset({
        "id", "ts", "desktop_id", "container_key", "session_id", "tool_call_id",
        "request_id", "kind", "status", "duration_ms", "summary", "detail", "diag_id",
    }),
    "kv_store": frozenset({"key", "value", "updated_at"}),
    "cron_jobs": frozenset({"id", "assistant_session_id", "assistant_command_id", "revision"}),
    "cron_runs": frozenset(
        {
            "id", "trace_context", "assistant_task_id", "assistant_submission_id",
            "assistant_configuration_id", "assistant_result_id", "assistant_slot",
        }
    ),
    "agent_driver_states": frozenset(
        {
            "session_id",
            "user_id",
            "generation",
            "run_id",
            "owner_id",
            "phase",
            "trigger_message_id",
            "lease_expires_at",
            "abort_requested_at",
            "started_at",
            "updated_at",
            "turn_epoch",
            "run_origin",
            "run_progress",
        }
    ),
    "agent_inbox_items": frozenset(
        {
            "id",
            "user_id",
            "project_id",
            "session_id",
            "client_id",
            "request_digest",
            "delivery",
            "target",
            "prompt",
            "attachments",
            "agent",
            "model",
            "video_model",
            "video_resolution",
            "variant",
            "output_format",
            "state",
            "message_id",
            "result_message_id",
            "run_id",
            "generation",
            "turn_id",
            "step_id",
            "claim_token",
            "claim_owner",
            "claim_expires_at",
            "outcome",
            "error",
            "accepted_at",
            "claimed_at",
            "canceled_at",
            "settled_at",
            "delivery_attempts",
            "delivery_last_error",
            "created_at",
            "updated_at",
        }
    ),
    "external_effects": frozenset(
        {
            "id",
            "tenant_id",
            "project_id",
            "session_id",
            "run_id",
            "run_generation",
            "adapter",
            "provider",
            "operation",
            "idempotency_key",
            "request_hash",
            "safe_context",
            "resource_id",
            "resource_epoch",
            "resource_owner_kind",
            "resource_owner_id",
            "state",
            "attempt_count",
            "reconcile_count",
            "claim_generation",
            "claim_kind",
            "claim_token",
            "claim_owner",
            "claim_expires_at",
            "provider_handle",
            "provider_receipt",
            "projection",
            "last_error",
            "reconcile_after",
            "prepared_at",
            "submitting_at",
            "accepted_at",
            "completed_at",
            "created_at",
            "updated_at",
        }
    ),
    "resource_control_leases": frozenset({
        "id", "resource_type", "provider", "physical_id", "workspace_id",
        "desktop_record_id", "owner_kind", "owner_id", "epoch", "status",
        "admission_state", "expires_at", "last_observation_ref", "created_at", "updated_at",
        "remote_journal_id", "remote_status",
    }),
    "external_effect_evidence": frozenset(
        {
            "id",
            "effect_id",
            "sequence",
            "claim_generation",
            "phase",
            "evidence",
            "created_at",
        }
    ),
    "agent_events": frozenset(
        {
            "id",
            "session_id",
            "user_id",
            "sequence",
            "event_key",
            "kind",
            "run_id",
            "generation",
            "turn_id",
            "step_id",
            "message_id",
            "part_id",
            "tool_call_id",
            "payload",
            "created_at",
        }
    ),
    # Every model request checkpoint writes the bodies it cites here.
    "model_request_contents": frozenset({"user_id", "digest", "kind", "body", "created_at"}),
    "subagent_descriptors": frozenset(
        {
            "id",
            "user_id",
            "project_id",
            "parent_session_id",
            "child_session_id",
            "root_session_id",
            "parent_descriptor_id",
            "depth",
            "subagent_type",
            "lifecycle",
            "state",
            "generation",
            "active_activation_id",
            "interrupt_requested_generation",
            "interrupt_applied_generation",
            "created_at",
            "updated_at",
            "settled_at",
        }
    ),
    "subagent_activations": frozenset(
        {
            "id",
            "descriptor_id",
            "user_id",
            "project_id",
            "parent_session_id",
            "parent_message_id",
            "parent_part_id",
            "parent_run_id",
            "parent_generation",
            "descriptor_generation",
            "kind",
            "child_session_id",
            "child_trigger_message_id",
            "child_run_id",
            "child_generation",
            "state",
            "claim_token",
            "claim_owner",
            "claim_expires_at",
            "task_title",
            "created_at",
            "updated_at",
            "completed_at",
        }
    ),
    "subagent_outbox": frozenset(
        {
            "activation_id",
            "descriptor_id",
            "user_id",
            "project_id",
            "parent_session_id",
            "parent_message_id",
            "parent_part_id",
            "state",
            "outcome",
            "result_payload",
            "created_at",
            "updated_at",
            "ready_at",
            "delivered_at",
        }
    ),
    "sessions": frozenset({"tool_exposure_state", "variant", "quality", "metadata", "api_key_id", "light_production"}),
    "parts": frozenset(
        {
            "stream_seq",
            "canonical_tool_id",
            "wire_tool_name",
            "provider_binding_digest",
            "provider_dialect",
        }
    ),
    "internal_parts": frozenset(
        {
            "id",
            "session_id",
            "message_id",
            "user_id",
            "kind",
            "capability_key_digest",
            "response_chain_id",
            "stream_seq",
            "origin_seq",
            "dedupe_key",
            "data",
            "created_at",
        }
    ),
}


def _missing_readiness_schema(connection) -> tuple[str, ...]:
    """Return stable table/column identifiers missing from one SQL database."""
    inspector = sa.inspect(connection)
    available_tables = set(inspector.get_table_names())
    missing: list[str] = []
    for table, required_columns in _READINESS_SCHEMA.items():
        if table not in available_tables:
            missing.append(table)
            continue
        available_columns = {column["name"] for column in inspector.get_columns(table)}
        missing.extend(
            f"{table}.{column}"
            for column in sorted(required_columns - available_columns)
        )
    return tuple(missing)


async def database_schema_ready() -> bool:
    """Check connectivity and the minimum schema required by this release."""
    try:
        engine = get_engine()
        async with engine.connect() as connection:
            missing = await connection.run_sync(_missing_readiness_schema)
        if missing:
            log.error("Database schema is not ready missing=%s", ",".join(missing))
            return False
        return True
    except Exception as exc:
        log.error("Database readiness check failed error_type=%s", type(exc).__name__)
        return False


@asynccontextmanager
async def get_db_session(*, read_only: bool = False) -> AsyncIterator[AsyncSession]:
    """Short-lived session. A read-only caller releases its snapshot without committing.

    Usage:
        async with get_db_session() as session:
            result = await session.execute(...)
    """
    if _session_factory is None:
        raise RuntimeError("Database engine not initialized. Call init_engine() first.")

    session = _session_factory()
    try:
        yield session
        if not read_only:
            from core.timing import span
            with span("db.commit"):
                await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async def begin_snapshot(db: AsyncSession) -> None:
    """Call before the first query: one consistent, read-only snapshot."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    else:
        # sqlite3 legacy transaction mode otherwise leaves SELECT outside BEGIN.
        await db.execute(sa.text("BEGIN"))


# SQLAlchemy's identity map holds rows weakly: once the code that loaded a
# row drops it, a later ``db.get`` of the same key in the same transaction
# sends the SELECT again. These rows are kept until the transaction ends.
_HELD_ROWS = "openbox.held_rows"


def hold_for_transaction(db: Any, row: Any) -> None:
    """Keep ``row`` in ``db``'s identity map until the current transaction ends.

    For a row read under a lock the transaction keeps (the owned Session
    row's): another ``db.get`` of it in the same transaction then returns
    the row already read instead of selecting it again. A later
    transaction of the same session reads afresh, as without the hold.
    """
    session = getattr(db, "sync_session", db)
    session.info.setdefault(_HELD_ROWS, []).append(row)


@sa.event.listens_for(sa.orm.Session, "after_transaction_end")
def _release_held_rows(session, transaction) -> None:
    if transaction.parent is None:
        session.info.pop(_HELD_ROWS, None)


async def close_engine() -> None:
    """Close the engine and release all connections."""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
        log.info("Database engine closed")
