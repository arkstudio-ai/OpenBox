"""The bodies a provider request was built from, stored once per owner and digest.

``model.requested`` cites each system fragment, tool-definition set and
request-only addition by its SHA-256 digest; this table holds each distinct
body once, so a request can be rebuilt after the code, flags, Skill catalogue
or session state that produced it have changed
(``session.request_checkpoint``). Rows are written in the checkpoint's
transaction; a checkpoint citing a row stored over a day ago refreshes its
``created_at``, and rows no request has cited for ``model_request_retention_days``
are deleted (``prune_model_request_contents``). Request-only text marked
transient (recalled memory, memory-derived prompt sections) never gets a row.
Rows belong to their owner and go with the user.
"""
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base


class ModelRequestContent(Base):
    __tablename__ = "model_request_contents"

    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    # SHA-256 of ``body``: the digest the checkpoint already records.
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    # "system", "tools" or "addition".
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # The canonical JSON bytes the digest is taken over (ASCII).
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # When the body was stored or last refreshed by a checkpoint citing it (retention counts from it).
    created_at: Mapped[datetime] = mapped_column(nullable=False)

    __table_args__ = (
        CheckConstraint("kind IN ('system', 'tools', 'addition')", name="ck_model_request_contents_kind"),
        Index("ix_model_request_contents_created", "created_at"),
    )
