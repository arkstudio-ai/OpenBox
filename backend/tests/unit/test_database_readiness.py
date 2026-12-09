"""The public health probe must fail before additive migrations land."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from db.base import _missing_readiness_schema, _upgrade_desktop_billing_columns


_INTERNAL_PART_COLUMNS = (
    ("id", "VARCHAR PRIMARY KEY"),
    ("session_id", "VARCHAR"),
    ("message_id", "VARCHAR"),
    ("user_id", "VARCHAR"),
    ("kind", "VARCHAR"),
    ("capability_key_digest", "VARCHAR"),
    ("response_chain_id", "VARCHAR"),
    ("stream_seq", "INTEGER"),
    ("origin_seq", "INTEGER"),
    ("dedupe_key", "VARCHAR"),
    ("data", "TEXT"),
    ("created_at", "DATETIME"),
)

_CLOUD_DESKTOP_COLUMNS = (
    "channel_kind VARCHAR",
    "private_ip VARCHAR",
    "tunnel_port INTEGER",
    "tunnel_bind VARCHAR",
    "tunnel_pubkey TEXT",
    "tunnel_fingerprint VARCHAR",
    "action_api_key_hash VARCHAR",
    "action_api_key_ciphertext TEXT",
    "tunnel_state VARCHAR",
    "last_seen_at DATETIME",
    "channel_error TEXT",
    "pool_state VARCHAR",
    "pool VARCHAR",
    "assigned_at DATETIME",
    "released_at DATETIME",
    "spec VARCHAR",
    "golden_image_id VARCHAR",
    "last_snapshot_at DATETIME",
)


def _create_current_schema(connection, *, missing_internal_column: str | None = None):
    connection.exec_driver_sql("CREATE TABLE kv_store (key VARCHAR PRIMARY KEY, value TEXT, updated_at DATETIME)")
    from db.models.memory_protocol import MemoryChangeClock, MemoryWriteReceipt, MemoryExperience
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoComposeAlias
    for model in (MemoryChangeClock, MemoryWriteReceipt, MemoryExperience, FileAsset, VideoComposeAlias):
        model.__table__.create(connection)
    from db.models.media_template import (
        MediaTemplate, MediaTemplateAdminTrial, MediaTemplateEdition, MediaTemplateImport, MediaTemplateReview,
        MediaTemplateSubmission, MediaTemplateTrial,
    )
    for model in (MediaTemplate, MediaTemplateEdition, MediaTemplateTrial, MediaTemplateAdminTrial,
                  MediaTemplateSubmission, MediaTemplateReview, MediaTemplateImport):
        model.__table__.create(connection)
    from db.models.question import QuestionCheckpoint, SessionExecution
    from db.models.agent_driver import AgentDriverState
    from db.models.agent_event import AgentEvent
    from db.models.agent_inbox import AgentInboxItem
    from db.models.external_effect import ExternalEffect, ExternalEffectEvidence
    from db.models.model_request_content import ModelRequestContent
    from db.models.resource_control import ResourceControlLease
    from db.models.subagent import SubagentDescriptor, SubagentOutbox, SubagentActivation
    for model in (AgentDriverState, AgentEvent, ModelRequestContent, AgentInboxItem, ResourceControlLease, ExternalEffect,
                  ExternalEffectEvidence, SubagentDescriptor, SubagentOutbox, SubagentActivation):
        model.__table__.create(connection)
    from db.models.desktop_activation import DesktopActivation
    from db.models.desktop_event import DesktopEvent
    for model in (QuestionCheckpoint, SessionExecution, DesktopActivation, DesktopEvent):
        model.__table__.create(connection)
    from db.models.cron import CronJob, CronRun
    CronJob.__table__.create(connection)
    CronRun.__table__.create(connection)
    from db.models.billing import BillingCompletionDelivery, BillingRefund, CreativeTeamWorkspace, ImageChargeReservation, BillingSubscription, CreditBalance, CreditLedger, PaymentOrder, PaymentOrderRequest, UsageEvent
    from db.models.reseller import ResellerCommission, ResellerStatement, Reseller, ResellerCoupon, ResellerCouponRedemption, ResellerCustomer, ResellerCustomerReport, ResellerMember
    for model in (Reseller, ResellerMember, ResellerCustomer, ResellerCustomerReport, ResellerCoupon):
        model.__table__.create(connection)
    for model in (CreditBalance, CreditLedger, PaymentOrder, UsageEvent, BillingSubscription, PaymentOrderRequest,
                  BillingCompletionDelivery, BillingRefund, ImageChargeReservation, ResellerCommission, ResellerStatement,
                  CreativeTeamWorkspace):
        model.__table__.create(connection)
    ResellerCouponRedemption.__table__.create(connection)
    connection.exec_driver_sql(
        "CREATE TABLE sessions (id VARCHAR PRIMARY KEY, tool_exposure_state TEXT, variant VARCHAR, "
        "quality VARCHAR, metadata TEXT, api_key_id VARCHAR, light_production TEXT)"
    )
    from db.models.api_key import ApiKey
    ApiKey.__table__.create(connection)
    connection.exec_driver_sql(
        "CREATE TABLE parts ("
        "id VARCHAR PRIMARY KEY, stream_seq INTEGER, canonical_tool_id VARCHAR, "
        "wire_tool_name VARCHAR, provider_binding_digest VARCHAR, provider_dialect VARCHAR)"
    )
    internal_columns = ", ".join(
        f"{name} {column_type}"
        for name, column_type in _INTERNAL_PART_COLUMNS
        if name != missing_internal_column
    )
    connection.exec_driver_sql(f"CREATE TABLE internal_parts ({internal_columns})")
    connection.exec_driver_sql(
        "CREATE TABLE cloud_desktops (id VARCHAR PRIMARY KEY, "
        + ", ".join(_CLOUD_DESKTOP_COLUMNS)
        + ")"
    )
    connection.exec_driver_sql(
        "CREATE TABLE fleet_snapshots (id VARCHAR PRIMARY KEY, taken_at DATETIME, "
        "source VARCHAR, ok BOOLEAN, payload TEXT, error TEXT)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE fleet_alerts (id VARCHAR PRIMARY KEY, rule VARCHAR, severity VARCHAR, "
        "resource_type VARCHAR, resource_id VARCHAR, message TEXT, detail TEXT, "
        "first_seen_at DATETIME, last_seen_at DATETIME, resolved_at DATETIME, "
        "acked_by VARCHAR, acked_at DATETIME, muted_until DATETIME)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE pool_purchases (id VARCHAR PRIMARY KEY, desktop_id VARCHAR, "
        "unit_price NUMERIC, currency VARCHAR, quantity INTEGER, request_id VARCHAR, "
        "status VARCHAR, created_by VARCHAR, created_at DATETIME, error TEXT)"
    )


def test_readiness_reports_the_private_exposure_schema_as_required():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE sessions (id VARCHAR PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE parts (id VARCHAR PRIMARY KEY)")
        missing = _missing_readiness_schema(connection)

    assert "sessions.tool_exposure_state" in missing
    assert "sessions.light_production" in missing
    assert "parts.canonical_tool_id" in missing
    assert "internal_parts" in missing
    assert "cloud_desktops" in missing
    engine.dispose()


@pytest.mark.parametrize(
    "missing_column",
    [name for name, _column_type in _INTERNAL_PART_COLUMNS],
)
def test_readiness_rejects_each_missing_internal_parts_column(missing_column):
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_current_schema(
            connection,
            missing_internal_column=missing_column,
        )
        assert _missing_readiness_schema(connection) == (
            f"internal_parts.{missing_column}",
        )
    engine.dispose()


def test_readiness_accepts_the_complete_current_schema():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_current_schema(connection)
        assert _missing_readiness_schema(connection) == ()
    engine.dispose()


@pytest.mark.parametrize("table", ["cron_jobs", "cron_runs"])
def test_readiness_rejects_pre_assistant_schedule_tables(table):
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_current_schema(connection)
        connection.exec_driver_sql(f"DROP TABLE {table}")
        connection.exec_driver_sql(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, trace_context TEXT)")
        missing = _missing_readiness_schema(connection)
        expected = ({"assistant_session_id", "assistant_command_id", "revision"} if table == "cron_jobs" else
            {"assistant_task_id", "assistant_submission_id", "assistant_configuration_id", "assistant_result_id", "assistant_slot"})
        assert set(missing) == {f"{table}.{field}" for field in expected}
    engine.dispose()


@pytest.mark.parametrize("table", ["question_checkpoints", "session_executions"])
def test_readiness_requires_the_durable_question_migration(table):
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_current_schema(connection)
        connection.exec_driver_sql(f"DROP TABLE {table}")
        assert _missing_readiness_schema(connection) == (table,)
    engine.dispose()


def test_readiness_requires_the_model_request_contents_migration():
    """Every request checkpoint writes the bodies it cites; a database without the table cannot run a turn."""
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_current_schema(connection)
        connection.exec_driver_sql("DROP TABLE model_request_contents")
        assert _missing_readiness_schema(connection) == ("model_request_contents",)
    engine.dispose()


@pytest.mark.parametrize("table", ["credit_balances", "usage_events", "credit_ledger", "payment_orders", "billing_subscriptions",
                                   "payment_order_requests", "image_charge_reservations"])
def test_readiness_rejects_missing_billing_migration(table):
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_current_schema(connection)
        connection.exec_driver_sql(f"DROP TABLE {table}")
        assert _missing_readiness_schema(connection) == (table,)
    engine.dispose()


def test_desktop_upgrade_preserves_old_orders_and_is_repeatable():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE payment_orders (id TEXT PRIMARY KEY, credits NUMERIC)")
        connection.exec_driver_sql("INSERT INTO payment_orders (id, credits) VALUES ('existing', 25)")
        _upgrade_desktop_billing_columns(connection)
        _upgrade_desktop_billing_columns(connection)
        assert connection.exec_driver_sql("SELECT id, credits, kind, product FROM payment_orders").one() == (
            "existing", 25, "topup", None,
        )
    engine.dispose()


def test_desktop_billing_meter_upgrade_preserves_legacy_rows():
    from db.base import _upgrade_desktop_billing_meters

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE workspaces (id TEXT PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO workspaces VALUES ('existing')")
        connection.exec_driver_sql(
            "CREATE TABLE credit_balances (workspace_id TEXT PRIMARY KEY, balance NUMERIC, updated_at DATETIME)"
        )
        connection.exec_driver_sql("INSERT INTO credit_balances VALUES ('existing', 25, '2026-12-06')")
        for table in ("credit_ledger", "usage_events"):
            connection.exec_driver_sql(
                f"CREATE TABLE {table} (id TEXT PRIMARY KEY, workspace_id TEXT, created_at DATETIME)"
            )
            connection.exec_driver_sql(f"INSERT INTO {table} (id) VALUES ('existing')")
        _upgrade_desktop_billing_meters(connection)
        _upgrade_desktop_billing_meters(connection)
        assert connection.exec_driver_sql("SELECT meter, balance, updated_at FROM credit_balances").one() == (
            "video", 25, "2026-12-06",
        )
        for table in ("credit_ledger", "usage_events"):
            assert connection.exec_driver_sql(f"SELECT id, meter FROM {table}").one() == ("existing", "video")
        assert sa.inspect(connection).get_pk_constraint("credit_balances")["constrained_columns"] == [
            "workspace_id", "meter",
        ]
    engine.dispose()


def test_desktop_trace_context_upgrade_preserves_old_runs_and_is_repeatable():
    from db.base import _upgrade_desktop_trajectory_columns
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        for table in ("session_executions", "cron_runs"):
            connection.exec_driver_sql(f"CREATE TABLE {table} (id TEXT PRIMARY KEY)")
            connection.exec_driver_sql(f"INSERT INTO {table} VALUES ('existing')")
        _upgrade_desktop_trajectory_columns(connection)
        _upgrade_desktop_trajectory_columns(connection)
        for table in ("session_executions", "cron_runs"):
            assert connection.exec_driver_sql(f"SELECT id, trace_context FROM {table}").one() == ("existing", None)
    engine.dispose()


@pytest.mark.parametrize("table,column", [
    ("session_executions", "trace_context"), ("cron_runs", "trace_context"),
])
def test_readiness_requires_trajectory_migration_columns(table, column):
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_current_schema(connection)
        for index in sa.inspect(connection).get_indexes(table):
            if column in index.get("column_names", []):
                connection.exec_driver_sql(f'DROP INDEX "{index["name"]}"')
        connection.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
        assert _missing_readiness_schema(connection) == (f"{table}.{column}",)
    engine.dispose()


def test_desktop_upgrade_keeps_original_image_hold_currency_and_adds_media_columns():
    from db.base import (Base, _upgrade_desktop_assistant_columns, _upgrade_desktop_media_admission)

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        Base.metadata.create_all(conn)
        conn.exec_driver_sql("ALTER TABLE image_charge_reservations DROP COLUMN credits_per_cny")
        conn.exec_driver_sql("ALTER TABLE billing_refunds DROP COLUMN provider_confirmed_at")
        conn.exec_driver_sql("ALTER TABLE media_template_editions DROP COLUMN source_workflow")
        conn.exec_driver_sql("ALTER TABLE media_template_editions DROP COLUMN video_spec")
        conn.exec_driver_sql("DROP INDEX ix_usage_session_admission")
        conn.exec_driver_sql("ALTER TABLE usage_events DROP COLUMN media_admitted_at")
        conn.exec_driver_sql("""
            INSERT INTO image_charge_reservations
                (key, workspace_id, user_id, session_id, first_asset_id, asset_ids, model,
                 credits, price, created_at, check_after)
            VALUES ('legacy', 'w', 'u', 's', 'a', '["a"]', 'm', 0.3, '{}',
                    '2026-12-01', '2026-12-02')
        """)
        for _ in range(2):
            _upgrade_desktop_assistant_columns(conn)
            _upgrade_desktop_media_admission(conn)
        assert conn.exec_driver_sql(
            "SELECT credits, credits_per_cny, created_at FROM image_charge_reservations"
        ).one() == (0.3, 1, "2026-12-01")
        for table, required in (("usage_events", {"media_admitted_at"}),
                                ("billing_refunds", {"provider_confirmed_at"}),
                                ("media_template_editions", {"video_spec", "source_workflow"})):
            assert required <= {col["name"] for col in sa.inspect(conn).get_columns(table)}
    engine.dispose()
