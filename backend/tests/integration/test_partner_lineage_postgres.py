"""Run the real recursive partner-lineage CTE on PostgreSQL."""
from datetime import datetime, timezone
from uuid import uuid4

from api.v1.ids import internal_id
from billing.partner import context_for_session, is_partner_session
from db.base import get_db_session
from db.models.session import Session
from db.models.subagent import SubagentDescriptor
from session.session import create_session
from tests.integration.test_billing_postgres import new_account, postgres  # noqa: F401
from tests.unit.test_v1_routes import client, key_identity


async def test_verified_task_and_cron_lineage_under_postgresql(postgres):
    user, ordinary = await new_account()
    scope = {"user_id": user["id"], "workspace_id": ordinary.workspace_id}
    async with client(key_identity(scope["user_id"], scope["workspace_id"])) as http:
        response = await http.post("/sessions", json={"title": "Partner ancestry"})
    assert response.status_code == 201, response.text
    root_id = internal_id(response.json()["id"], "session")
    child = await create_session(parent_id=root_id, **scope)
    task_cron = await create_session(parent_id=child.id, kind="cron", **scope)
    ordinary_fork = await create_session(parent_id=root_id, **scope)
    fork_cron = await create_session(parent_id=ordinary_fork.id, kind="cron", **scope)
    _, other_workspace = await new_account()
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(SubagentDescriptor(
            id=uuid4().hex, user_id=scope["user_id"], project_id=child.project_id,
            parent_session_id=root_id, child_session_id=child.id, root_session_id=root_id,
            depth=1, subagent_type="explore", lifecycle="one_shot", generation=1, created_at=now, updated_at=now,
        ))
        await db.flush()
        assert db.bind.dialect.name == "postgresql"
        assert (await db.get(Session, child.id)).api_key_id is None
        assert (await db.get(Session, task_cron.id)).api_key_id is None
        assert await is_partner_session(db, task_cron.id, workspace_id=scope["workspace_id"])
        assert not await is_partner_session(db, task_cron.id, workspace_id=other_workspace.workspace_id)
        assert not await is_partner_session(db, fork_cron.id, workspace_id=scope["workspace_id"])
    assert await context_for_session(child.id) is None
    assert await context_for_session(task_cron.id) is None
