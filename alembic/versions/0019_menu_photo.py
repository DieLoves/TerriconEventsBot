"""Remember whether the bot screen of a user is a photo, which cannot be edited into text.

Photo screens sent by the previous version count as text until they are replaced: the bot
tries to edit them once, as before, and sends a new message.

Revision ID: 0019_menu_photo
Revises: 0018_hidden_at
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_menu_photo"
down_revision: str | None = "0018_hidden_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("current_menu_is_photo", sa.Boolean(), nullable=False, server_default="false"),
    )


def downgrade() -> None:
    op.drop_column("users", "current_menu_is_photo")
