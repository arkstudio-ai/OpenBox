"""Creative team workspaces: usage is recorded at normal prices, never limited and never debited.

A platform administrator marks the workspace (``billing/admin.py``). Every
admission gate asks here before it refuses, and settlement skips the ledger
post, so the usage statistics stay complete while the balance stands still.
"""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.billing import CreativeTeamWorkspace


async def is_creative_team(db: AsyncSession, workspace_id: str | None) -> bool:
    if not workspace_id:
        return False
    return await db.scalar(select(CreativeTeamWorkspace.workspace_id).where(
        CreativeTeamWorkspace.workspace_id == workspace_id)) is not None


async def creative_team_workspaces(db: AsyncSession, workspace_ids: list[str]) -> set[str]:
    if not workspace_ids:
        return set()
    return set(await db.scalars(select(CreativeTeamWorkspace.workspace_id).where(
        CreativeTeamWorkspace.workspace_id.in_(workspace_ids))))
