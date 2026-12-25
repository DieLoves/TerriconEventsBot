"""Never queue the same reminder twice, not even after it has been sent.

The batch key of a digest is unique only while the batch is active. The key of a reminder
names the user, the event, its start and the kind of the reminder, and stays taken.

Downgrade deletes the reminders: the previous version cannot read their payload.

Revision ID: 0021_reminder_key
Revises: 0020_event_attendance
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021_reminder_key"
down_revision: str | None = "0020_event_attendance"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "uq_notification_outbox_reminder_key",
        "notification_outbox",
        ["batch_key"],
        unique=True,
        postgresql_where=sa.text("batch_key LIKE 'reminder:%'"),
    )


def downgrade() -> None:
    op.drop_index("uq_notification_outbox_reminder_key", "notification_outbox")
    op.execute("DELETE FROM notification_outbox WHERE batch_key LIKE 'reminder:%'")
