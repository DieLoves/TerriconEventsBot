"""Keep the batch key unique only among outboxes that are still to be sent.

Revision ID: 0015_active_batch_key
Revises: 0014_mass_missing
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_active_batch_key"
down_revision: str | None = "0014_mass_missing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_notification_outbox_batch_key", "notification_outbox", type_="unique")
    op.create_index(
        "uq_notification_outbox_active_batch_key",
        "notification_outbox",
        ["batch_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'retry_wait', 'processing')"),
    )


def downgrade() -> None:
    op.drop_index("uq_notification_outbox_active_batch_key", "notification_outbox")
    # Repeated keys get the row id appended; an active outbox keeps the original one.
    op.execute(
        """
        UPDATE notification_outbox AS outbox
        SET batch_key = left(outbox.batch_key, 230) || ':dup:' || outbox.id
        FROM (
            SELECT id, row_number() OVER (
                PARTITION BY batch_key
                ORDER BY (status IN ('pending', 'retry_wait', 'processing')) DESC, id DESC
            ) AS position
            FROM notification_outbox
        ) AS ranked
        WHERE ranked.id = outbox.id AND ranked.position > 1
        """
    )
    op.create_unique_constraint(
        "uq_notification_outbox_batch_key", "notification_outbox", ["batch_key"]
    )
