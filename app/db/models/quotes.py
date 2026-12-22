"""A customer's pick among the insurer quotes their advisor shared.

The quotes themselves live in the CRM (``crm.quote_requests`` / ``crm.quote_offers``)
and are only READ here. When the client chooses one on the portal, the choice is
written to this table (the portal's own schema); the CRM pulls it on its next
sync, notes it on the request and gives the advisor a task to close the sale.
``quote_request_id`` / ``offer_id`` point into the CRM schema, so they carry no
foreign key. A client may change their mind: every pick is kept, newest wins.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Text, func
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import UUIDPrimaryKeyMixin


class QuoteChoice(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "quote_choices"

    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    quote_request_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    offer_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_quote_choices_user_id", "user_id"),
        Index("ix_quote_choices_quote_request_id", "quote_request_id"),
    )
