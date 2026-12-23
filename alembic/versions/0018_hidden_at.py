"""Remember when an event was hidden, to tell cancelled events from past ones.

Events hidden by the previous version take the time of their last cancellation,
or of their last update when no cancellation was recorded.

Revision ID: 0018_hidden_at
Revises: 0017_broadcast_locale
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018_hidden_at"
down_revision: str | None = "0017_broadcast_locale"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("events", sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True))
    # Plain SQL leaves updated_at alone: its onupdate belongs to the ORM.
    op.execute(
        """
        UPDATE events SET hidden_at = COALESCE(
            (
                SELECT max(change.created_at) FROM domain_changes AS change
                WHERE change.event_id = events.id
                  AND change.notification_type = 'cancellation'
            ),
            events.updated_at
        )
        WHERE events.state = 'hidden'
        """
    )


def downgrade() -> None:
    op.drop_column("events", "hidden_at")
