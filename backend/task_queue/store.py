"""Local task ownership and cancellation alongside the DBOS system tables."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, MetaData, String, UniqueConstraint, Uuid, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SCHEMA = "openbox_tasks"


class TaskBase(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA)


class TaskRequest(TaskBase):
    __tablename__ = "task_requests"
    __table_args__ = (
        UniqueConstraint("workspace_id", "task_type", "idempotency_key_hash"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(128))
    task_type: Mapped[str] = mapped_column(String(96))
    queue: Mapped[str] = mapped_column(String(96))
    business_id: Mapped[str | None] = mapped_column(String(160))
    idempotency_key_hash: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
