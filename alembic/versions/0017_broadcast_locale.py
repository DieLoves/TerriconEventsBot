"""Keep the language of a broadcast delivery from its first claim.

Rows of the previous version stay NULL until the worker claims them again.

Revision ID: 0017_broadcast_locale
Revises: 0016_skipped_delivery
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017_broadcast_locale"
down_revision: str | None = "0016_skipped_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The type of users.locale; it belongs to revision 0001.
_LOCALE = postgresql.ENUM("ru", "kz", name="locale", create_type=False)


def upgrade() -> None:
    op.add_column("broadcast_deliveries", sa.Column("locale", _LOCALE, nullable=True))


def downgrade() -> None:
    op.drop_column("broadcast_deliveries", "locale")
