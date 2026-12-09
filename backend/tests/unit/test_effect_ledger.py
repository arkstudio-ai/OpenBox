"""Fault-injection coverage for the generic external-effect protocol."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql, sqlite

from agent import driver
import agent.effect_ledger as effects
from db.base import get_db_session
from db.models.external_effect import ExternalEffect, ExternalEffectEvidence
from db.models.project import Project
from db.models.session import Session
from db.models.user import User
from db.models.workspace import Workspace


async def _evidence(effect_id: str) -> list[dict]:
    """The effect's evidence rows, oldest first."""
    async with get_db_session() as db:
        rows = (await db.scalars(select(ExternalEffectEvidence).where(ExternalEffectEvidence.effect_id == effect_id)
                                 .order_by(ExternalEffectEvidence.sequence))).all()
    return [{"phase": row.phase, "evidence": dict(row.evidence or {})} for row in rows]


async def _seed(prefix: str = "effect"):
    suffix = uuid4().hex[:12]
    user_id = f"{prefix}-user-{suffix}"
    project_id = f"{prefix}-project-{suffix}"
    session_id = f"{prefix}-session-{suffix}"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(User(
            id=user_id,
            username=user_id,
            created_at=now,
            updated_at=now,
        ))
        await db.flush()
        workspace_id = f"ws-{suffix}"
        db.add(Workspace(id=workspace_id, owner_user_id=user_id, name="Effects", created_at=now, updated_at=now))
        await db.flush()
        db.add(Project(
            id=project_id,
            user_id=user_id,
            workspace_id=workspace_id, name="Effect test",
            slug=f"effect-{suffix}",
            created_at=now,
            updated_at=now,
        ))
        await db.flush()
        db.add(Session(
            id=session_id, workspace_id=workspace_id,
            user_id=user_id,
            project_id=project_id,
            status="idle",
            created_at=now,
            updated_at=now,
        ))
    lease = await driver.reserve_run(session_id, user_id)
    fence = effects.EffectRunFence(
        session_id=session_id,
        tenant_id=user_id,
        run_id=lease.run_id,
        generation=lease.generation,
    )
    return user_id, project_id, session_id, lease, fence


@contextmanager
def reconciling(adapter: str, reconciler):
    """The production plugins plus ``reconciler`` as the adapter named ``adapter``, registered
    the way a product registers its EffectAdapter at startup."""
    from agent.extensions import use
    from kernel_plugins import production_extensions
    registry = production_extensions()
    reconciler.name = adapter
    reconciler.owner_acknowledgeable = getattr(reconciler, "owner_acknowledgeable", False)
    registry.add_effect_adapter(reconciler)
    with use(registry):
        yield


async def _prepare(fence, project_id, *, adapter: str, logical_key: str = "call"):
    return await effects.prepare_effect(
        fence,
        adapter=adapter,
        provider="test-provider",
        operation="create",
        logical_key=logical_key,
        request_payload={"prompt": "你好😀", "size": "1024x1024"},
        project_id=project_id,
        safe_context={"text": "Unicode 路径/你好😀"},
    )


async def _expire_claim(effect_id: str) -> None:
    async with get_db_session() as db:
        await db.execute(
            update(ExternalEffect)
            .where(ExternalEffect.id == effect_id)
            .values(claim_expires_at=datetime.now(timezone.utc) - timedelta(seconds=2))
        )


@pytest.mark.asyncio
async def test_stable_effect_identity_rebinds_only_a_proven_pre_send_generation():
    _user, project, session, first, fence = await _seed("stable")
    prepared = await _prepare(fence, project, adapter="stable-adapter")
    duplicate = await _prepare(fence, project, adapter="stable-adapter")
    assert duplicate.snapshot.effect_id == prepared.snapshot.effect_id
    assert duplicate.snapshot.idempotency_key == prepared.snapshot.idempotency_key
    assert duplicate.created is False

    abandoned = await effects.claim_effect_for_dispatch(
        prepared.snapshot.effect_id, fence
    )
    await effects.abandon_effect_before_dispatch(
        abandoned, reason="injected_pre_send_stop"
    )

    assert await first.release(session_status="idle") is True
    second = await driver.reserve_run(session, fence.tenant_id)
    second_fence = effects.EffectRunFence(
        session, fence.tenant_id, second.run_id, second.generation
    )
    rebound = await _prepare(second_fence, project, adapter="stable-adapter")
    assert rebound.snapshot.effect_id == prepared.snapshot.effect_id
    assert rebound.snapshot.run_generation == second.generation

    claim = await effects.claim_effect_for_dispatch(
        rebound.snapshot.effect_id, second_fence
    )
    await effects.settle_effect(
        claim,
        state="failed",
        error={"code": "test_cleanup_before_dispatch"},
    )
    await second.release(session_status="idle")


@pytest.mark.asyncio
async def test_same_logical_identity_rejects_request_hash_drift():
    _user, project, _session, lease, fence = await _seed("hash-drift")
    prepared = await _prepare(fence, project, adapter="hash-drift-adapter")
    with pytest.raises(effects.EffectConflictError):
        await effects.prepare_effect(
            fence,
            adapter="hash-drift-adapter",
            provider="test-provider",
            operation="create",
            logical_key="call",
            request_payload={"prompt": "different"},
        )
    claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
    await effects.settle_effect(claim, state="failed", error={"code": "cleanup"})
    await lease.release(session_status="idle")


@pytest.mark.asyncio
async def test_dispatch_guard_after_send_marker_makes_zero_external_calls_when_run_is_lost():
    _user, project, _session, lease, fence = await _seed("before-send")
    prepared = await _prepare(fence, project, adapter="before-send-adapter")
    claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
    await effects.mark_effect_submitting(claim)
    assert await lease.release(session_status="idle") is True

    provider_calls = 0
    with pytest.raises(driver.LeaseLostError):
        await effects.assert_effect_dispatchable(claim)
        provider_calls += 1
    assert provider_calls == 0

    await _expire_claim(prepared.snapshot.effect_id)
    assert await effects.recover_effect_once(prepared.snapshot.effect_id) == "manual_review"
    assert (await effects.get_effect(prepared.snapshot.effect_id)).state == "manual_review"


@pytest.mark.asyncio
async def test_provider_response_lost_before_receipt_commit_is_never_redispatched():
    _user, project, _session, lease, fence = await _seed("response-loss")
    prepared = await _prepare(fence, project, adapter="no-query-adapter")
    claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
    await effects.mark_effect_submitting(claim)
    await effects.assert_effect_dispatchable(claim)

    # Fault boundary: provider returned, process died before receipt commit.
    provider_calls = 1
    assert await lease.release(session_status="idle") is True
    await _expire_claim(prepared.snapshot.effect_id)
    outcome = await effects.recover_effect_once(prepared.snapshot.effect_id)
    assert outcome == "manual_review"
    assert provider_calls == 1
    snapshot = await effects.get_effect(prepared.snapshot.effect_id)
    assert snapshot.state == "manual_review"
    assert snapshot.attempt_count == 1


@pytest.mark.asyncio
async def test_slow_provider_keeps_dispatch_claim_alive_until_receipt(monkeypatch):
    # SQLite's statement clock is second-resolution, so a two-second test TTL
    # still guarantees at least one full second before the first renewal.
    monkeypatch.setattr(effects, "EFFECT_LEASE_SECONDS", 2)
    _user, project, _session, lease, fence = await _seed("slow-provider")
    prepared = await _prepare(fence, project, adapter="slow-provider-adapter")
    claim = await effects.claim_effect_for_dispatch(
        prepared.snapshot.effect_id,
        fence,
    )
    await effects.mark_effect_submitting(claim)
    await effects.assert_effect_dispatchable(claim)

    async def slower_than_initial_claim():
        await asyncio.sleep(2.4)
        return {"provider_task": "completed"}

    response = await effects.run_with_effect_claim_heartbeat(
        claim,
        slower_than_initial_claim(),
    )
    assert response == {"provider_task": "completed"}
    accepted = await effects.record_effect_accepted(
        claim,
        provider_handle="slow-provider-task",
        receipt=response,
    )
    assert accepted.state == "accepted"
    assert accepted.provider_handle == "slow-provider-task"
    await effects.settle_effect(
        claim,
        state="manual_review",
        error={"code": "test_cleanup"},
    )
    await lease.release(session_status="idle")


@pytest.mark.asyncio
async def test_stale_agent_generation_cannot_publish_final_projection():
    _user, project, _session, lease, fence = await _seed("stale-projection")
    adapter = f"stale-projection-adapter-{uuid4().hex[:8]}"
    prepared = await _prepare(fence, project, adapter=adapter)
    claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
    await effects.mark_effect_submitting(claim)
    await effects.record_effect_accepted(
        claim,
        provider_handle="provider-task-stale",
        receipt={"task_id": "provider-task-stale"},
    )
    await lease.release(session_status="idle")
    with pytest.raises(driver.LeaseLostError):
        await effects.settle_effect(
            claim,
            state="succeeded",
            projection={"must_not_publish": True},
        )
    snapshot = await effects.get_effect(prepared.snapshot.effect_id)
    assert snapshot.state == "accepted"
    assert snapshot.projection is None
    await _expire_claim(prepared.snapshot.effect_id)
    assert await effects.recover_effect_once(prepared.snapshot.effect_id) == "manual_review"


@pytest.mark.asyncio
async def test_claim_takeover_fences_a_late_old_worker_receipt():
    _user, project, _session, lease, fence = await _seed("takeover")
    prepared = await _prepare(fence, project, adapter="takeover-adapter")
    old = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
    await effects.mark_effect_submitting(old)
    assert await lease.release(session_status="idle") is True
    await _expire_claim(prepared.snapshot.effect_id)

    replacement = await effects._claim_for_reconcile(prepared.snapshot.effect_id)
    assert replacement is not None
    assert replacement.generation == old.generation + 1
    with pytest.raises(effects.EffectLeaseLostError):
        await effects.record_effect_accepted(
            old,
            provider_handle="provider-task-late",
            receipt={"task_id": "provider-task-late"},
        )
    await effects.settle_effect(
        replacement,
        state="manual_review",
        error={"code": "receipt_arrived_after_takeover"},
    )


@pytest.mark.asyncio
async def test_receipt_and_projection_rollback_together_when_projector_fails():
    _user, project, _session, lease, fence = await _seed("atomic")
    prepared = await _prepare(fence, project, adapter="atomic-adapter")
    claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
    await effects.mark_effect_submitting(claim)
    await effects.record_effect_accepted(
        claim,
        provider_handle="task-atomic",
        receipt={"version": 1},
    )

    async def broken_projector(_db, row, _projection):
        row.safe_context = {"should": "roll back"}
        raise RuntimeError("injected projection failure")

    with pytest.raises(RuntimeError, match="injected"):
        await effects.settle_effect(
            claim,
            state="succeeded",
            receipt={"version": 2},
            projection={"asset_ids": ["asset-1"]},
            projector=broken_projector,
        )
    after_failure = await effects.get_effect(prepared.snapshot.effect_id)
    assert after_failure.state == "accepted"
    assert after_failure.provider_receipt == {"version": 1}
    assert after_failure.projection is None
    assert after_failure.safe_context == {"text": "Unicode 路径/你好😀"}
    phases = [item["phase"] for item in await _evidence(prepared.snapshot.effect_id)]
    assert "succeeded" not in phases

    settled = await effects.settle_effect(
        claim,
        state="succeeded",
        receipt={"version": 2},
        projection={"asset_ids": ["asset-1"]},
    )
    assert settled.provider_receipt == {"version": 2}
    assert settled.projection == {"asset_ids": ["asset-1"]}
    await lease.release(session_status="idle")


def test_field_aware_secret_scrub_preserves_ordinary_unicode_text_exactly():
    ordinary = "示例 api_key=sk-not-a-real-key；路径/资料/你好😀.txt"
    safe = effects.sanitize_public_evidence({
        "text": ordinary,
        "api_key": "sk-real-secret",
        "Authorization": "Bearer secret",
        "nested": {
            "put_url": "https://oss.example.test/key?Signature=secret",
            "note": ordinary,
        },
    })
    assert safe["text"] == ordinary
    assert safe["nested"]["note"] == ordinary
    assert safe["api_key"] == "[redacted]"
    assert safe["Authorization"] == "[redacted]"
    assert safe["nested"]["put_url"] == "[redacted]"
    assert "secret" not in str(safe)


@pytest.mark.asyncio
async def test_bounded_restart_scanner_reconciles_only_the_requested_batch():
    _user, project, _session, lease, fence = await _seed("bounded")
    adapter = f"bounded-adapter-{uuid4().hex[:8]}"

    class Reconciler:
        can_reconcile_without_handle = True

        async def reconcile(self, effect):
            return effects.ReconcileDecision(
                state="succeeded",
                projection={"effect_id": effect.effect_id},
            )

    effect_ids = []
    for index in range(2):
        prepared = await _prepare(
            fence,
            project,
            adapter=adapter,
            logical_key=f"call-{index}",
        )
        claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
        await effects.mark_effect_submitting(claim)
        await effects.record_effect_accepted(
            claim,
            provider_handle=None,
            receipt={"query_key": prepared.snapshot.idempotency_key},
        )
        effect_ids.append(prepared.snapshot.effect_id)
    await lease.release(session_status="idle")
    for effect_id in effect_ids:
        await _expire_claim(effect_id)

    # The scanner is global and ordered by updated_at. These two rows model
    # the oldest outstanding work even when another case left an eligible row.
    async with get_db_session() as db:
        await db.execute(update(ExternalEffect).where(ExternalEffect.id.in_(effect_ids))
                         .values(updated_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))

    with reconciling(adapter, Reconciler()):
        first = await effects.recover_external_effects_once(limit=1)
        assert first.scanned == 1
        assert first.reconciled == 1
        states = [(await effects.get_effect(effect_id)).state for effect_id in effect_ids]
        assert states.count("succeeded") == 1
        second = await effects.recover_external_effects_once(limit=1)
        assert second.reconciled == 1
    final_states = [
        (await effects.get_effect(effect_id)).state for effect_id in effect_ids
    ]
    assert final_states == ["succeeded", "succeeded"]


@pytest.mark.asyncio
async def test_rows_of_a_live_run_do_not_hold_up_the_recovery_scan():
    """The scan leaves a live run's effects to that run, so they never fill its batch."""
    adapter = f"live-adapter-{uuid4().hex[:8]}"

    class Reconciler:
        can_reconcile_without_handle = True

        async def reconcile(self, effect):
            return effects.ReconcileDecision(state="succeeded", projection={"effect_id": effect.effect_id})

    async def accepted(prefix):
        _user, project, _session, lease, fence = await _seed(prefix)
        prepared = await _prepare(fence, project, adapter=adapter)
        claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
        await effects.mark_effect_submitting(claim)
        await effects.record_effect_accepted(
            claim, provider_handle=None, receipt={"query_key": prepared.snapshot.idempotency_key})
        await _expire_claim(prepared.snapshot.effect_id)
        return prepared.snapshot.effect_id, lease

    with reconciling(adapter, Reconciler()):
        live_id, live_lease = await accepted("live-run")
        ended_id, ended_lease = await accepted("ended-run")
        await ended_lease.release(session_status="idle")
        # The live run's row is the oldest outstanding work.
        async with get_db_session() as db:
            await db.execute(update(ExternalEffect).where(ExternalEffect.id == live_id)
                             .values(updated_at=datetime(1999, 1, 1, tzinfo=timezone.utc)))
            await db.execute(update(ExternalEffect).where(ExternalEffect.id == ended_id)
                             .values(updated_at=datetime(1999, 1, 2, tzinfo=timezone.utc)))
        scan = await effects.recover_external_effects_once(limit=1)
        assert scan.reconciled == 1
        assert (await effects.get_effect(ended_id)).state == "succeeded"
        assert (await effects.get_effect(live_id)).state == "accepted"
        await live_lease.release(session_status="idle")


@pytest.mark.asyncio
async def test_stale_prepared_intent_closes_as_definite_no_send():
    _user, project, _session, lease, fence = await _seed("prepared-recovery")
    prepared = await _prepare(fence, project, adapter="prepared-recovery-adapter")
    await lease.release(session_status="idle")
    async with get_db_session() as db:
        await db.execute(
            update(ExternalEffect)
            .where(ExternalEffect.id == prepared.snapshot.effect_id)
            .values(
                prepared_at=datetime.now(timezone.utc)
                - timedelta(seconds=effects.PREPARED_RECOVERY_GRACE_SECONDS + 1)
            )
        )
    assert await effects.recover_effect_once(prepared.snapshot.effect_id) == "failed_before_dispatch"
    snapshot = await effects.get_effect(prepared.snapshot.effect_id)
    assert snapshot.state == "failed"
    phases = await _evidence(prepared.snapshot.effect_id)
    assert phases[-1]["evidence"]["provider_called"] is False


@pytest.mark.asyncio
async def test_owner_acknowledgment_releases_only_parked_desktop_effects_and_never_resends():
    user, project, session, lease, fence = await _seed("acknowledge")
    rows = {}
    for adapter, state in (("sandbox_tool", "manual_review"), ("computer", "manual_review"),
                           ("image_gen_fixture", "manual_review"), ("sandbox_runtime", "outcome_unknown")):
        prepared = await _prepare(fence, project, adapter=adapter)
        claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
        await effects.mark_effect_submitting(claim)
        await effects.record_effect_outcome_unknown(claim, error={"code": "response_lost"})
        rows[adapter] = prepared.snapshot.effect_id
    await lease.release(session_status="idle")
    for adapter in ("sandbox_tool", "computer", "image_gen_fixture"):
        assert await effects.recover_effect_once(rows[adapter]) == "manual_review"
    async with get_db_session() as db:
        released = await effects.acknowledge_parked_effects_locked(db, tenant_id=user,
            session_ids=[session], actor_user_id=user, command_id="ack-command")
        assert await effects.acknowledge_parked_effects_locked(db, tenant_id="someone-else",
            session_ids=[session], actor_user_id=user, command_id="foreign") == []
    assert sorted(released) == sorted([rows["sandbox_tool"], rows["computer"]])
    for adapter, expected in (("sandbox_tool", "failed"), ("computer", "failed"),
                              ("image_gen_fixture", "manual_review"), ("sandbox_runtime", "outcome_unknown")):
        assert (await effects.get_effect(rows[adapter])).state == expected
    phases = await _evidence(rows["sandbox_tool"])
    assert phases[-1]["phase"] == "acknowledged"
    assert phases[-1]["evidence"]["command_id"] == "ack-command"
    assert phases[-1]["evidence"]["outcome_verified"] is False
    # Released is not dispatchable: the same call can never be sent again.
    second = await driver.reserve_run(session, user)
    retry = effects.EffectRunFence(session, user, second.run_id, second.generation)
    again = await _prepare(retry, project, adapter="sandbox_tool")
    assert again.snapshot.state == "failed"
    with pytest.raises(effects.EffectNotDispatchableError):
        await effects.claim_effect_for_dispatch(again.snapshot.effect_id, retry)
    await second.release(session_status="idle")


@pytest.mark.asyncio
async def test_the_registered_adapter_admits_its_resource_and_says_whether_the_owner_may_release_it():
    """The ledger knows no product's adapters: each registers its resource admission and owner release."""
    from agent.extensions import use
    from agent.resource_fence import ResourceFence
    from kernel_plugins import production_extensions

    checks = []

    class Parked:
        name, owner_acknowledgeable, can_reconcile_without_handle = "parked-fixture", True, False

        async def validate_locked(self, db, fence, **check):
            checks.append((fence, check))

    class Queried:
        name, owner_acknowledgeable, can_reconcile_without_handle = "queried-fixture", False, False

    registry = production_extensions()
    registry.add_effect_adapter(Parked())
    registry.add_effect_adapter(Queried())
    resource = ResourceFence("lease-fixture", 1, "automation", "workspace-fixture")
    with use(registry):
        user, project, session, lease, fence = await _seed("registered-adapter")

        async def prepare(adapter, *, bound):
            return await effects.prepare_effect(fence, adapter=adapter, provider="test-provider",
                operation="create", logical_key=adapter, request_payload={}, project_id=project,
                resource_fence=resource if bound else None)

        with pytest.raises(effects.EffectNotDispatchableError, match="cannot admit a physical resource"):
            await prepare("queried-fixture", bound=True)
        rows = {}
        for adapter, bound in (("parked-fixture", True), ("queried-fixture", False)):
            prepared = await prepare(adapter, bound=bound)
            claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
            await effects.mark_effect_submitting(claim)
            await effects.record_effect_outcome_unknown(claim, error={"code": "response_lost"})
            rows[adapter] = prepared.snapshot.effect_id
        assert {checked for checked, _ in checks} == {resource}
        scope = {"tenant_id": user, "session_id": session}
        assert [check for _, check in checks[:2]] == [{**scope, "require_open": False}, scope]
        sent = [check for _, check in checks if "effect" in check]
        assert sent and sent[0]["effect"].id == rows["parked-fixture"] and sent[0]["consume"] is True
        await lease.release(session_status="idle")
        for adapter in rows:
            assert await effects.recover_effect_once(rows[adapter]) == "manual_review"
        async with get_db_session() as db:
            released = await effects.acknowledge_parked_effects_locked(db, tenant_id=user,
                session_ids=[session], actor_user_id=user, command_id="ack-command")
        assert released == [rows["parked-fixture"]]
        assert (await effects.get_effect(rows["queried-fixture"])).state == "manual_review"


def test_an_effect_adapter_registers_once_with_both_flags():
    from agent.extensions import IncompleteRegistration, KernelExtensions

    class Adapter:
        name, owner_acknowledgeable, can_reconcile_without_handle = "fixture", False, False

    registry = KernelExtensions()
    registry.add_effect_adapter(Adapter())
    with pytest.raises(ValueError, match="already registered"):
        registry.add_effect_adapter(Adapter())
    for flaw in ({"owner_acknowledgeable": "yes"}, {"name": ""}, {"name": "x" * 65}):
        broken = Adapter()
        broken.__dict__.update(flaw)
        with pytest.raises(IncompleteRegistration):
            KernelExtensions().add_effect_adapter(broken)

    class Unflagged:
        name = "unflagged"

    with pytest.raises(IncompleteRegistration, match="owner_acknowledgeable"):
        KernelExtensions().add_effect_adapter(Unflagged())


def test_database_lease_expressions_use_server_clocks_for_sqlite_and_postgres():
    class Bind:
        def __init__(self, dialect):
            self.dialect = dialect

    class Db:
        def __init__(self, dialect):
            self._bind = Bind(dialect)

        def get_bind(self):
            return self._bind

    pg_expr = effects._database_expiry(Db(postgresql.dialect()))
    sqlite_expr = effects._database_expiry(Db(sqlite.dialect()))
    assert "clock_timestamp" in str(
        pg_expr.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "datetime" in str(
        sqlite_expr.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
    )


def test_dispatch_cas_keeps_all_caller_identity_values_bound_on_sqlite_and_postgres():
    class Bind:
        def __init__(self, dialect):
            self.dialect = dialect

    class Db:
        def __init__(self, dialect):
            self._bind = Bind(dialect)

        def get_bind(self):
            return self._bind

    marker = "effect'; DROP TABLE external_effects; --"
    fence = effects.EffectRunFence(
        session_id="session' OR 1=1 --",
        tenant_id="tenant' OR 1=1 --",
        run_id="run' OR 1=1 --",
        generation=7,
    )
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        statement = effects._dispatch_claim_statement(
            Db(dialect),
            effect_id=marker,
            fence=fence,
            token="token' OR 1=1 --",
            owner_id="worker' OR 1=1 --",
        )
        compiled = statement.compile(dialect=dialect)
        sql = str(compiled)
        bound_values = set(compiled.params.values())
        assert marker not in sql
        assert fence.session_id not in sql
        assert fence.tenant_id not in sql
        assert fence.run_id not in sql
        assert marker in bound_values
        assert fence.session_id in bound_values
        assert fence.tenant_id in bound_values
        assert fence.run_id in bound_values
        assert "token' OR 1=1 --" in bound_values
        assert "worker' OR 1=1 --" in bound_values


@pytest.mark.asyncio
async def test_image_adapter_runs_prepare_receipt_and_projection_end_to_end(monkeypatch):
    import core.oss
    import image.tools.generate as image_mod
    from db.models.file_asset import FileAsset
    from image.tools.generate import ImageGenArgs, ProviderTarget, StoredImage
    from tool.framework.tool import ToolContext

    user, project, session, lease, fence = await _seed("image-e2e")
    # A single OSS/materialization phase may exceed the normal effect TTL.
    # Keep this test short while proving that accepted effects are renewed
    # until their product projection commits.
    monkeypatch.setattr(effects, "EFFECT_LEASE_SECONDS", 2)
    settings = SimpleNamespace(
        default_size="auto",
        default_quality="medium",
        output_format="png",
        dedupe=False,
    )
    monkeypatch.setattr(
        image_mod,
        "_configured_target",
        lambda: (
            ProviderTarget(
                "openai", "gpt-image-2", "secret", "https://gateway.test/v1", 60
            ),
            settings,
        ),
    )
    monkeypatch.setattr(core.oss, "get_oss", lambda: object())
    monkeypatch.setattr(image_mod, "_load_inputs", _empty_inputs)
    provider_calls = 0

    async def provider(*_args, **_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return [b"\x89PNG\r\n\x1a\npaid-image"]

    async def store(_ctx, _oss, data, _fmt, _name, _prompt, _mode, _index, _total, *, reserved_asset):
        await asyncio.sleep(2.4)
        async with get_db_session() as db:
            await db.execute(
                update(FileAsset)
                .where(FileAsset.id == reserved_asset.id)
                .values(status="ready", size=len(data), mime="image/png")
            )
        return StoredImage(
            reserved_asset.id,
            reserved_asset.name,
            "image/png",
            len(data),
            f"/workspace/{reserved_asset.name}",
            attached=True,
            materialized=True,
        )

    monkeypatch.setattr(image_mod, "_call_provider", provider)
    monkeypatch.setattr(image_mod, "_store_output", store)
    ctx = ToolContext(
        user_id=user,
        project_id=project,
        session_id=session,
        message_id="message-image",
        part_id="part-image-stable",
        run_id=fence.run_id,
        run_generation=fence.generation,
        _assert_current=lease.assert_current,
    )
    result = await image_mod.execute(ImageGenArgs(prompt="画一个你好😀"), ctx)
    assert result.metadata["asset_ids"]
    assert provider_calls == 1
    async with get_db_session() as db:
        ledger = (
            await db.execute(
                select(ExternalEffect).where(
                    ExternalEffect.tenant_id == user,
                    ExternalEffect.adapter == "image_gen",
                )
            )
        ).scalar_one()
    assert ledger.state == "succeeded"
    assert ledger.attempt_count == 1
    assert ledger.projection["asset_ids"] == result.metadata["asset_ids"]
    phases = [item["phase"] for item in await _evidence(ledger.id)]
    assert phases == ["prepared", "claim_acquired", "submitting", "accepted", "succeeded"]
    await lease.release(session_status="idle")


async def _empty_inputs(_refs, _mask, _ctx, _oss):
    return [], None


@pytest.mark.parametrize("lost", [False, True])
async def test_transient_heartbeat_revalidates_before_publishing_result(monkeypatch, lost):
    from sqlalchemy.exc import OperationalError
    from unittest.mock import AsyncMock
    _user, project, _session, lease, fence = await _seed("heartbeat-outage")
    prepared = await _prepare(fence, project, adapter="heartbeat-test")
    claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, fence)
    await effects.mark_effect_submitting(claim)
    renewed = asyncio.Event()
    real = effects.renew_effect_claim
    tries = 0
    async def renew(current):
        nonlocal tries
        tries += 1
        if tries <= 2:
            raise OperationalError("renew", {}, OSError("connection interrupted"))
        if lost:
            raise effects.EffectLeaseLostError("another worker owns generation")
        result = await real(current)
        renewed.set()
        return result
    monkeypatch.setattr(effects, "renew_effect_claim", renew)
    async def request():
        await renewed.wait()
        return "receipt"
    op = AsyncMock(side_effect=request)
    try:
        if lost:
            with pytest.raises(effects.EffectLeaseLostError):
                await effects.run_with_effect_claim_heartbeat(claim, op(), heartbeat_interval_seconds=.02)
        else:
            assert await effects.run_with_effect_claim_heartbeat(claim, op(), heartbeat_interval_seconds=.02) == "receipt"
        assert tries >= 3 and op.await_count == 1
    finally:
        await lease.release(session_status="idle")


async def test_provider_result_racing_unconfirmed_renewal_needs_a_live_fence(monkeypatch):
    from sqlalchemy.exc import OperationalError
    completed = asyncio.Event()
    checks = 0
    async def renew(_claim):
        nonlocal checks
        checks += 1
        if checks == 1:
            raise OperationalError("renew", {}, OSError("connection lost"))
        if checks == 2:
            completed.set()
            await asyncio.Event().wait()
        raise effects.EffectLeaseLostError("dispatch ownership expired")
    async def operation():
        await completed.wait()
        return "result arrived while DB ownership was unknown"

    monkeypatch.setattr(effects, "renew_effect_claim", renew)
    with pytest.raises(effects.EffectLeaseLostError):
        await effects.run_with_effect_claim_heartbeat(SimpleNamespace(effect_id="race", generation=1,
            lease_expires_at=datetime.now(timezone.utc) + timedelta(seconds=5)), operation(),
                                                      heartbeat_interval_seconds=.05)
    assert checks == 3

async def test_continuous_renewal_outage_stops_at_last_confirmed_expiry(monkeypatch):
    from sqlalchemy.exc import OperationalError
    from unittest.mock import AsyncMock
    expiry = datetime.now(timezone.utc) + timedelta(seconds=.2)
    claim = SimpleNamespace(effect_id="outage", generation=1, lease_expires_at=expiry)
    renew = AsyncMock(side_effect=OperationalError("renew", {}, OSError("offline")))
    monkeypatch.setattr(effects, "renew_effect_claim", renew)
    stopped = asyncio.Event()

    async def request():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(effects.EffectLeaseLostError):
        await asyncio.wait_for(effects.run_with_effect_claim_heartbeat(
            claim, request(), heartbeat_interval_seconds=.015), 2)
    assert stopped.is_set() and renew.await_count >= 2 and datetime.now(timezone.utc) >= expiry
