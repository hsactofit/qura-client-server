"""quote choices: the client picks one of the insurer quotes shared with them

Revision ID: 0008_quote_choices
Revises: 0007_phone_verified_at
Create Date: 2026-12-23

The CRM's quotation desk shares insurer quotes with the customer. On the portal
the client can now see them side by side and choose one; the pick is stored in
``quote_choices`` (this schema) and the CRM pulls it into the request.

Non-destructive: one new table.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0008_quote_choices"
down_revision: str | None = "0007_phone_verified_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "quote_choices",
        sa.Column("id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", UUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("quote_request_id", UUID, nullable=False),
        sa.Column("offer_id", UUID, nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_quote_choices_user_id", "quote_choices", ["user_id"])
    op.create_index("ix_quote_choices_quote_request_id", "quote_choices", ["quote_request_id"])


def downgrade() -> None:
    op.drop_index("ix_quote_choices_quote_request_id", table_name="quote_choices")
    op.drop_index("ix_quote_choices_user_id", table_name="quote_choices")
    op.drop_table("quote_choices")
