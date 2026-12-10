"""Inbox helpers: link derivation, allow-listing, visibility, paging, retention."""
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from auth.mobile import now
from db.base import get_db_session
from db.models.notification import Notification
from db.models.user import User
from db.models.workspace import Workspace, WorkspaceMember
from notifications import inbox


def test_link_for_maps_business_kinds_to_allow_listed_targets():
    assert inbox.link_for("task_completed", workspace_id="w", session_id="s") == {
        "kind": "session", "workspaceId": "w", "sessionId": "s"}
    assert inbox.link_for("cron_failed", workspace_id="w", action_id="job") == {
        "kind": "cron", "workspaceId": "w", "jobId": "job"}
    assert inbox.link_for("publish_done", workspace_id="w", action_id="pub") == {
        "kind": "auth_center", "workspaceId": "w", "jobId": "pub"}
    assert inbox.link_for("platform_auth_expired", workspace_id="w", action_id="acc") == {
        "kind": "auth_center", "workspaceId": "w"}
    assert inbox.link_for("skill_pending") == {"kind": "admin_skills"}
    assert inbox.link_for("skill_approved", workspace_id="w") == {"kind": "skills", "workspaceId": "w"}
    assert inbox.link_for("system_test") is None


@pytest.mark.parametrize("link", [
    {"kind": "url", "url": "https://localhost/x"},          # session producers never carry URLs
    {"kind": "session", "sessionId": "s"},                  # missing workspace
    {"kind": "topic", "slug": "Bad Slug"},
    {"kind": "open_app"},
    "not-a-dict",
])
def test_validate_link_rejects_unsafe_shapes(link):
    with pytest.raises(ValueError):
        inbox.validate_link(link)


def test_validate_link_allows_first_party_urls_only_on_known_hosts(monkeypatch):
    monkeypatch.setenv("ANNOUNCEMENT_LINK_HOSTS", "bossip.example")
    assert inbox.validate_link({"kind": "url", "url": "https://bossip.example/promo"}, first_party=True) == {
        "kind": "url", "url": "https://bossip.example/promo"}
    with pytest.raises(ValueError):
        inbox.validate_link({"kind": "url", "url": "https://evil.example/"}, first_party=True)
    with pytest.raises(ValueError):
        inbox.validate_link({"kind": "url", "url": "http://bossip.example/"}, first_party=True)
    assert inbox.validate_link({"kind": "session", "workspaceId": "w", "sessionId": "s", "panel": "desktop",
                                "control": 1, "extra": "dropped"}) == {
        "kind": "session", "workspaceId": "w", "sessionId": "s", "panel": "desktop", "control": True}


async def _scope():
    """Two workspaces; the user belongs only to the first."""
    user, other = uuid4().hex, uuid4().hex
    async with get_db_session() as db:
        for uid in (user, other):
            db.add(User(id=uid, username="u" + uid[:8], role="user", is_active=True, failed_login_count=0,
                        is_deleted=False, created_at=now(), updated_at=now()))
        mine, foreign = "ws" + uuid4().hex[:8], "ws" + uuid4().hex[:8]
        for wid, owner in ((mine, user), (foreign, other)):
            db.add(Workspace(id=wid, name=wid, owner_user_id=owner, kind="personal", is_deleted=False,
                             created_at=now(), updated_at=now()))
        await db.flush()
        db.add(WorkspaceMember(workspace_id=mine, user_id=user, role="owner", status="active",
                               created_at=now(), updated_at=now()))
        db.add(WorkspaceMember(workspace_id=foreign, user_id=other, role="owner", status="active",
                               created_at=now(), updated_at=now()))
        await db.commit()
    return user, mine, foreign


async def test_visibility_spans_memberships_and_hides_foreign_and_expired_rows():
    user, mine, foreign = await _scope()
    async with get_db_session() as db:
        visible_titles = ["own-in-mine", "own-account-level", "broadcast-in-mine"]
        await inbox.add_inbox(db, user_id=user, workspace_id=mine, kind="task_completed", title="own-in-mine")
        await inbox.add_inbox(db, user_id=user, workspace_id=None, kind="announcement", title="own-account-level",
                              category="notice")
        await inbox.add_inbox(db, user_id=None, workspace_id=mine, kind="desktop_login_reset", title="broadcast-in-mine")
        await inbox.add_inbox(db, user_id=user, workspace_id=foreign, kind="task_completed", title="own-in-foreign")
        await inbox.add_inbox(db, user_id=None, workspace_id=foreign, kind="desktop_login_reset", title="broadcast-foreign")
        await inbox.add_inbox(db, user_id=user, workspace_id=None, kind="announcement", title="expired",
                              category="notice", expires_at=now() - timedelta(seconds=1))
        await db.commit()
        rows, _ = await inbox.list_inbox(db, user, mine)
        assert sorted(r.title for r in rows) == sorted(visible_titles)
        assert await inbox.unread_counts(db, user, mine) == {"total": 3, "session": 1, "system": 1, "notice": 1}
        assert await inbox.mark_all_read(db, user, mine, "session") == 1
        assert (await inbox.unread_counts(db, user, mine))["total"] == 2


async def test_source_key_is_idempotent_and_resolution_marks_read():
    user, mine, _ = await _scope()
    async with get_db_session() as db:
        first = await inbox.add_inbox(db, user_id=user, workspace_id=mine, kind="input_required", title="q",
                                      source_key="question:1")
        again = await inbox.add_inbox(db, user_id=user, workspace_id=mine, kind="input_required", title="q2",
                                      source_key="question:1")
        assert again.id == first.id and again.title == "q"
        first_id = first.id
        await inbox.resolve_inbox(db, user, "question:1")
        await db.commit()
        row = await db.get(Notification, first_id)
        await db.refresh(row)
        assert row.resolved_at is not None and row.read_at is not None
        assert (await inbox.unread_counts(db, user, mine))["total"] == 0


async def test_cursor_paging_walks_every_row_once():
    user, mine, _ = await _scope()
    async with get_db_session() as db:
        for i in range(5):
            row = await inbox.add_inbox(db, user_id=user, workspace_id=mine, kind="task_completed", title=f"t{i}")
            row.created_at = now() - timedelta(minutes=5 - i)
        await db.commit()
        seen, cursor = [], None
        for _ in range(4):
            rows, cursor = await inbox.list_inbox(db, user, mine, cursor=cursor, limit=2)
            seen += [r.title for r in rows]
            if cursor is None:
                break
        assert seen == ["t4", "t3", "t2", "t1", "t0"]
        with pytest.raises(ValueError):
            await inbox.list_inbox(db, user, mine, cursor="nope")


async def test_sweep_applies_retention_by_category_and_expiry():
    user, mine, _ = await _scope()
    async with get_db_session() as db:
        old_session = await inbox.add_inbox(db, user_id=user, workspace_id=mine, kind="task_completed", title="old")
        old_session.created_at = now() - timedelta(days=91)
        keep_session = await inbox.add_inbox(db, user_id=user, workspace_id=mine, kind="task_completed", title="new")
        old_system = await inbox.add_inbox(db, user_id=user, workspace_id=mine, kind="publish_done", title="sys")
        old_system.created_at = now() - timedelta(days=400)
        long_expired = await inbox.add_inbox(db, user_id=user, workspace_id=None, kind="announcement", title="gone",
                                             category="notice", expires_at=now() - timedelta(days=31))
        ids = {name: row.id for name, row in (("old_session", old_session), ("keep_session", keep_session),
                                               ("old_system", old_system), ("long_expired", long_expired))}
        await db.commit()
        assert await inbox.sweep(db) == 2
        await db.commit()
        remaining = {r.id for r in (await db.scalars(
            select(Notification).where(Notification.user_id == user))).all()}
        assert remaining == {ids["keep_session"], ids["old_system"]}


async def test_janitor_resumes_a_fan_out_lost_with_its_process():
    from db.models.notification import Announcement
    from notifications import announcements
    user, _, _ = await _scope()
    other, _, _ = await _scope()
    third, _, _ = await _scope()
    async with get_db_session() as db:
        rows = {}
        for name, age in (("lost", timedelta(minutes=10)), ("running", timedelta(seconds=5))):
            rows[name] = Announcement(id=f"ann-{name}-{uuid4().hex[:8]}", status="published", title=name, body="",
                audience={"kind": "users", "ids": sorted([user, other, third])}, push=False,
                published_at=now() - age, created_by=user, created_at=now() - age, updated_at=now() - age)
            db.add(rows[name])
        await db.flush()
        lost, running = rows["lost"].id, rows["running"].id
        # The process stopped after a batch had committed one recipient's row.
        await announcements.deliver_to(db, rows["lost"], user)
        await db.commit()
    await announcements.InboxJanitor().tick()
    async with get_db_session() as db:
        def recipients(announcement_id):
            return select(Notification.user_id).where(Notification.announcement_id == announcement_id)
        assert set((await db.scalars(recipients(lost))).all()) == {user, other, third}
        resumed = await db.get(Announcement, lost)
        assert resumed.fanout_at is not None and resumed.fanout_count == 3
        # One that touched its row moments ago is still running somewhere.
        assert list((await db.scalars(recipients(running))).all()) == []
        assert (await db.get(Announcement, running)).fanout_at is None


async def test_push_outbox_rows_are_pruned_after_their_retention():
    from db.models.push import PushDelivery, PushMessage
    from notifications import runtime
    user, mine, _ = await _scope()
    async with get_db_session() as db:
        for name, expired_days in (("old-1", 31), ("old-2", 40), ("old-3", 60), ("recent", 29), ("live", -1)):
            expires = now() - timedelta(days=expired_days)
            db.add(PushMessage(id=f"{name}-{user}", user_id=user, event_key=f"probe:{name}", workspace_id=mine,
                               payload={}, created_at=expires - timedelta(hours=1), expires_at=expires))
            await db.flush()
            db.add(PushDelivery(id=f"delivery-{name}-{user}", message_id=f"{name}-{user}", user_id=user,
                                mobile_session_id="sid", binding_id=f"binding-{name}-{user}", status="accepted",
                                attempts=1, available_at=expires))
        await db.commit()
    assert (await runtime.prune_expired(batch=2))[0] == 3  # in pages of two
    async with get_db_session() as db:
        kept = {f"recent-{user}", f"live-{user}"}
        assert set((await db.scalars(select(PushMessage.id).where(PushMessage.user_id == user))).all()) == kept
        assert set((await db.scalars(select(PushDelivery.message_id).where(PushDelivery.user_id == user))).all()) == kept
    assert await runtime.prune_expired() == (0, None)


async def _push_outbox(user, workspace, expired_days: dict[str, int]):
    """An outbox holding only these messages (id: days since it expired), each with its delivery."""
    from sqlalchemy import delete
    from db.models.push import PushDelivery, PushMessage
    async with get_db_session() as db:
        await db.execute(delete(PushDelivery))
        await db.execute(delete(PushMessage))
        for message_id, days in expired_days.items():
            expires = now() - timedelta(days=days)
            db.add(PushMessage(id=message_id, user_id=user, event_key=f"probe:{message_id}", workspace_id=workspace,
                               payload={}, created_at=expires - timedelta(hours=1), expires_at=expires))
            await db.flush()
            db.add(PushDelivery(id=f"delivery-{message_id}", message_id=message_id, user_id=user,
                                mobile_session_id="sid", binding_id="binding", status="accepted",
                                attempts=1, available_at=expires))


async def _outbox_ids():
    from db.models.push import PushMessage
    async with get_db_session() as db:
        return sorted((await db.scalars(select(PushMessage.id))).all())


async def test_push_prune_walks_the_outbox_by_key_in_bounded_runs_that_resume(monkeypatch):
    """The cron tick runs push_prune inline: each run walks for a bounded time, a page of keys at
    a time (expires_at has no index), and the next run continues the walk until it is done."""
    import uuid
    from sqlalchemy import event, update
    import db.base as database
    from cron import internal_tasks
    from db.models.internal_task import InternalTaskState
    from db.models.push import PushDelivery
    from notifications import runtime

    user, mine, _ = await _scope()
    # Message ids are random (uuid4), so expired messages lie anywhere in key order.
    ids = {f"m{i}-{uuid.uuid4().hex[:6]}": days for i, days in enumerate((40, 31, 2, 60, 45, -1, 33))}
    await _push_outbox(user, mine, ids)
    kept = sorted(message_id for message_id, days in ids.items() if days < 30)
    monkeypatch.setattr(runtime, "_walk_after", None, raising=False)
    monkeypatch.setattr(runtime, "_next_walk_at", None, raising=False)
    monkeypatch.setattr(runtime, "PRUNE_BATCH", 2)
    monkeypatch.setattr(runtime, "PRUNE_BUDGET", timedelta(0), raising=False)  # one page per run
    internal_tasks.register_builtin_tasks()
    monkeypatch.setattr(internal_tasks, "_tasks", {"push_prune": internal_tasks._tasks["push_prune"]})
    monkeypatch.setattr(internal_tasks, "_not_before", {})

    reads = []

    def on_statement(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM push_messages" in statement:
            reads.append(" ".join(statement.split()))
    engine = database._engine.sync_engine
    event.listen(engine, "before_cursor_execute", on_statement)

    async def run_when_due():
        """One cron tick once push_prune's interval passed; the outbox reads it made."""
        async with get_db_session() as db:
            await db.execute(update(InternalTaskState).where(InternalTaskState.name == "push_prune")
                             .values(last_run_at=now() - timedelta(days=1)))
        internal_tasks._not_before.clear()
        reads.clear()
        await internal_tasks.tick()
        return list(reads)

    try:
        ordered = sorted(ids)
        for run in range(4):  # seven messages, two per page
            [page] = await run_when_due()
            # One page per run: bounded by key and limit, never filtered by expiry.
            assert "LIMIT" in page and "expires_at <" not in page
            assert run == 0 or "push_messages.id >" in page
            # The run deleted the expired messages of its page; the rest wait for the next runs.
            assert await _outbox_ids() == sorted(set(kept) | set(ordered[2 * (run + 1):]))
        async with get_db_session() as db:
            assert sorted(await db.scalars(select(PushDelivery.message_id))) == kept

        # The walk is done: the task comes due again, but walks again only a day later.
        assert await run_when_due() == []
        monkeypatch.setattr(runtime, "_next_walk_at", now())
        assert len(await run_when_due()) == 1
    finally:
        event.remove(engine, "before_cursor_execute", on_statement)
