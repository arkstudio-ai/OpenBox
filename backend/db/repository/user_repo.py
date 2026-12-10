"""PostgreSQL implementation of IUserRepo."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update

from db.base import get_db_session
from db.models.user import User


class PgUserRepo:
    async def create(self, *, id: str, username: str, password_hash: str | None,
                     email: str | None = None, role: str = "user",
                     oauth_provider: str | None = None, oauth_id: str | None = None,
                     avatar_url: str | None = None, ui_mode: str | None = None,
                     phone_number: str | None = None, coupon_code: str | None = None,
                     reseller_referral: str | None = None) -> dict:
        # password_hash is None for federated users (Logto/OIDC) — they never
        # authenticate against the local password path.
        now = datetime.now(timezone.utc)
        from core.identifier import generate_id
        from db.models.project import Project
        from db.models.workspace import Workspace, WorkspaceMember
        from project.workspace import DEFAULT_NAME, DEFAULT_SLUG

        workspace_id = generate_id()
        user = User(id=id, username=username, password_hash=password_hash,
                    email=email, phone_number=phone_number, role=role, oauth_provider=oauth_provider,
                    oauth_id=oauth_id, avatar_url=avatar_url,
                    created_at=now, updated_at=now)
        async with get_db_session() as session:
            session.add(user)
            await session.flush()
            session.add(
                Workspace(
                    id=workspace_id,
                    name=username,
                    owner_user_id=id,
                    kind="personal",
                    created_at=now,
                    updated_at=now,
                )
            )
            # The user and workspace form a deliberate two-way FK: a workspace
            # has an owner, while a user points at their default workspace.
            # Flush the workspace before inserting its member/default project,
            # then set the user's pointer, so PostgreSQL never observes a child
            # row whose workspace has not been persisted yet.
            await session.flush()
            session.add(
                WorkspaceMember(
                    workspace_id=workspace_id,
                    user_id=id,
                    role="owner",
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                Project(
                    id=generate_id(),
                    user_id=id,
                    workspace_id=workspace_id,
                    name=DEFAULT_NAME,
                    slug=DEFAULT_SLUG,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.flush()
            user.default_workspace_id = workspace_id
            if ui_mode is not None:
                from db.models.preference import UserPreference

                session.add(UserPreference(
                    id=generate_id(), user_id=id, extra={"ui_mode": ui_mode},
                ))
            if coupon_code or reseller_referral or phone_number:
                from reseller.attribution import bind_signup

                await bind_signup(session, workspace_id, at=now, coupon_code=coupon_code,
                                  referral=reseller_referral, verified_phone=phone_number)
        return {
            "id": id,
            "username": username,
            "email": email,
            "role": role,
            "default_workspace_id": workspace_id,
        }

    async def get_by_oauth(self, provider: str, oauth_id: str) -> dict | None:
        async with get_db_session() as session:
            result = await session.execute(
                select(User).where(
                    User.oauth_provider == provider,
                    User.oauth_id == oauth_id,
                    User.is_deleted == False,
                )
            )
            user = result.scalar_one_or_none()
            return _to_dict(user) if user else None

    async def get(self, user_id: str) -> dict | None:
        async with get_db_session() as session:
            result = await session.execute(
                select(User).where(User.id == user_id, User.is_deleted == False)
            )
            user = result.scalar_one_or_none()
            return _to_dict(user) if user else None

    async def get_by_email(self, email: str) -> dict | None:
        async with get_db_session() as session:
            result = await session.execute(
                select(User).where(func.lower(User.email) == email.lower(), User.is_deleted == False)
            )
            row = result.scalars().first()
            return _to_dict(row) if row else None

    async def get_by_username(self, username: str) -> dict | None:
        async with get_db_session() as session:
            result = await session.execute(
                select(User).where(User.username == username, User.is_deleted == False)
            )
            user = result.scalar_one_or_none()
            return _to_dict(user) if user else None

    async def update(self, user_id: str, **fields) -> dict | None:
        fields["updated_at"] = datetime.now(timezone.utc)
        async with get_db_session() as session:
            await session.execute(
                update(User).where(User.id == user_id).values(**fields)
            )
        return await self.get(user_id)

    async def sync_verified_phone(self, user_id: str, phone_number: str | None) -> None:
        async with get_db_session() as session:
            await session.execute(update(User).where(
                User.id == user_id,
                User.phone_number.is_distinct_from(phone_number),
            ).values(phone_number=phone_number))

    async def soft_delete(self, user_id: str) -> None:
        now = datetime.now(timezone.utc)
        async with get_db_session() as session:
            await session.execute(
                update(User).where(User.id == user_id).values(
                    is_deleted=True, deleted_at=now, updated_at=now
                )
            )

    async def record_password_attempt(
        self, user_id: str, *, password_matches: bool, max_failures: int, lock_duration: timedelta,
    ) -> tuple[datetime | None, bool] | None:
        """Return (lock deadline, newly locked), or None for an unavailable account."""
        async with get_db_session() as session:
            # Recheck under the row lock because password verification runs outside this transaction.
            user = await session.get(User, user_id, with_for_update=True)
            if user is None or user.is_deleted or not user.is_active:
                return None

            now = datetime.now(timezone.utc)
            locked_until = _lock_deadline(user.locked_until)
            if locked_until is not None:
                if locked_until > now:
                    return locked_until, False
                user.locked_until = None
                user.failed_login_count = 0

            if password_matches:
                user.failed_login_count = 0
                return None, False

            user.failed_login_count = (user.failed_login_count or 0) + 1
            if user.failed_login_count < max_failures:
                return None, False

            user.locked_until = now + lock_duration
            return user.locked_until, True

    async def lock_until(self, user_id: str, until: datetime | str) -> None:
        # locked_until is timestamptz on Postgres; asyncpg rejects ISO strings.
        if isinstance(until, str):
            until = datetime.fromisoformat(until)
        async with get_db_session() as session:
            await session.execute(
                update(User).where(User.id == user_id).values(locked_until=until)
            )


def _lock_deadline(value: datetime | None) -> datetime | None:
    # SQLite stores timestamps without their timezone. Lock deadlines are written in UTC.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _to_dict(user: User) -> dict:
    locked_until = _lock_deadline(user.locked_until)
    return {
        "id": user.id, "username": user.username, "email": user.email,
        "role": user.role, "is_active": user.is_active, "avatar_url": user.avatar_url,
        "oauth_provider": user.oauth_provider, "failed_login_count": user.failed_login_count,
        "locked_until": str(locked_until) if locked_until is not None else None,
        "monthly_cost_limit": float(user.monthly_cost_limit) if user.monthly_cost_limit else None,
        "password_hash": user.password_hash,
        "default_workspace_id": user.default_workspace_id,
        "created_at": str(user.created_at), "updated_at": str(user.updated_at),
    }
