"""A completion reward tied to committed, user-visible product deliveries."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.plans import plan_catalog
from billing.service import lock_balance, now, post_ledger
from billing.subscriptions import active_subscription
from core.log import create_logger
from db.base import get_db_session
from db.models.billing import BillingCompletionDelivery, CreditBalance, CreditLedger
from db.models.file_asset import FileAsset
from db.models.video_job import VideoJob
from db.models.workspace import Workspace

log = create_logger(__name__)

_OUTPUTS = {"poster": ("result", "generated_image"),
            "menu": ("result", "exported_pdf"),
            "footage_edit": ("final", "video_final")}


def _ledger_key(workspace_id: str) -> str:
    return f"completion_reward:{workspace_id}"


def eligible_personal_workspace(workspace: Workspace | None) -> bool:
    return bool(workspace and not workspace.is_deleted and workspace.kind == "personal"
                and workspace.plan_id in (None, "free"))


async def reward_granted(db: AsyncSession, workspace_id: str) -> bool:
    return await db.scalar(select(CreditLedger.id).where(CreditLedger.idempotency_key == _ledger_key(workspace_id))) is not None


async def rewarded_workspaces(db: AsyncSession, workspace_ids: list[str]) -> set[str]:
    if not workspace_ids:
        return set()
    rows = await db.scalars(select(CreditLedger.workspace_id).where(
        CreditLedger.idempotency_key.in_([_ledger_key(workspace_id) for workspace_id in workspace_ids]),
    ))
    return set(rows)


async def record_delivery(db: AsyncSession, session, part: dict) -> bool:
    """Record verified evidence in the same transaction as the assistant file part."""
    entry = session.light_entry
    expected = _OUTPUTS.get(entry)
    relation = part.get("relation") or {}
    if (expected is None or part.get("transient") or not part.get("asset_id")
            or expected != (relation.get("role"), relation.get("kind"))):
        return False
    asset = await db.get(FileAsset, part["asset_id"])
    if (asset is None or asset.workspace_id != session.workspace_id or asset.status != "ready"
            or asset.transient or asset.is_deleted or asset.source != "agent"):
        return False
    if entry == "poster" and not asset.mime.startswith("image/"):
        return False
    if entry == "menu" and asset.mime != "application/pdf":
        return False
    if entry == "footage_edit":
        job_id = (relation.get("metadata") or {}).get("job_id")
        job = await db.get(VideoJob, job_id) if job_id else None
        if (job is None or job.session_id != session.id or job.kind not in {"compose", "render"}
                or job.status != "completed" or job.output_asset_id != asset.id or not asset.mime.startswith("video/")):
            return False

    if db.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    recorded = await db.execute(insert(BillingCompletionDelivery).values(
        workspace_id=session.workspace_id, kind=entry, part_id=part["id"], asset_id=asset.id, delivered_at=now(),
    ).on_conflict_do_nothing(index_elements=["workspace_id", "kind"]))
    return recorded.rowcount == 1


async def _completed(db: AsyncSession, workspace_id: str) -> bool:
    delivered = set((await db.scalars(select(BillingCompletionDelivery.kind).where(
        BillingCompletionDelivery.workspace_id == workspace_id,
    ))).all())
    return _OUTPUTS.keys() <= delivered


async def grant_if_complete(db: AsyncSession, account: CreditBalance) -> None:
    """Serialize payout on the video account and retain one ledger receipt."""
    workspace_id = account.workspace_id
    reward = plan_catalog().plan("free").completion_video_credits
    if not reward or await reward_granted(db, workspace_id) or not await _completed(db, workspace_id):
        return
    if (not eligible_personal_workspace(await db.get(Workspace, workspace_id))
            or await active_subscription(db, workspace_id, now()) is not None):
        return
    post_ledger(db, account, amount=reward, kind="completion_reward",
                reference_id=workspace_id, key=_ledger_key(workspace_id))
    await db.flush()


async def settle_delivery_safely(workspace_id: str) -> None:
    """Pay after delivery commits. Billing reads also reconcile durable evidence."""
    try:
        async with get_db_session() as db:
            if await _completed(db, workspace_id):
                await grant_if_complete(db, await lock_balance(db, workspace_id))
    except Exception:
        log.exception("Completion reward pending for workspace %s", workspace_id)


def enqueue_reward(db: AsyncSession, workspace_id: str) -> None:
    """Reconcile after the owning session transaction releases its locks."""
    import asyncio

    from question.runtime import _after_commit

    def settle() -> None:
        task = asyncio.create_task(settle_delivery_safely(workspace_id))
        _pending_rewards.add(task)
        task.add_done_callback(_pending_rewards.discard)

    _after_commit(db, settle)


_pending_rewards: set = set()
