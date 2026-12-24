"""Remember events missing en masse and the ones the admin confirmed.

Revision ID: 0014_mass_missing
Revises: 0013_default_subscriptions
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_mass_missing"
down_revision: str | None = "0013_default_subscriptions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("suspected_missing_ids", "confirmed_missing_ids")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(
            "sync_state",
            sa.Column(
                name,
                postgresql.ARRAY(sa.BigInteger()),
                server_default=sa.text("'{}'::bigint[]"),
                nullable=False,
            ),
        )


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("sync_state", name)
