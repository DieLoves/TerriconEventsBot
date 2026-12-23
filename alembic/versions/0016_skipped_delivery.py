"""Add the delivery status of notifications that became outdated before sending.

Downgrade turns skipped rows into sent ones: the previous version treats every other
status as a message still to be sent or as a failure to report to the admin. Their
``sent_at`` stays empty.

Revision ID: 0016_skipped_delivery
Revises: 0015_active_batch_key
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_skipped_delivery"
down_revision: str | None = "0015_active_batch_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("notification_outbox", "notification_deliveries", "broadcast_deliveries")
_ACTIVE = "status IN ('pending', 'retry_wait', 'processing')"
# Partial indexes whose condition mentions the type: (name, table, columns, unique, condition).
_INDEXES = (
    (
        "uq_notification_outbox_active_batch_key",
        "notification_outbox",
        ["batch_key"],
        True,
        _ACTIVE,
    ),
    (
        "ix_notification_outbox_pending_available",
        "notification_outbox",
        ["available_at"],
        False,
        "status IN ('pending', 'retry_wait')",
    ),
    (
        "ix_notification_outbox_claimable",
        "notification_outbox",
        ["available_at", "locked_at"],
        False,
        _ACTIVE,
    ),
    (
        "ix_notification_outbox_active_user_id",
        "notification_outbox",
        ["user_id"],
        False,
        _ACTIVE,
    ),
    (
        "ix_notification_deliveries_unbundled_user_id_id",
        "notification_deliveries",
        ["user_id", "id"],
        False,
        "status = 'pending' AND outbox_id IS NULL",
    ),
    (
        "ix_broadcast_deliveries_claimable",
        "broadcast_deliveries",
        ["next_attempt_at", "locked_at"],
        False,
        _ACTIVE,
    ),
    (
        "ix_broadcast_deliveries_active_user_id",
        "broadcast_deliveries",
        ["user_id"],
        False,
        _ACTIVE,
    ),
)


def upgrade() -> None:
    # A new enum value is unusable until its transaction commits, so a later revision of the
    # same run could not mention it. The block commits the revisions applied before this one.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE delivery_status ADD VALUE IF NOT EXISTS 'skipped'")


def downgrade() -> None:
    for name, table, _, _, _ in _INDEXES:
        op.drop_index(name, table)
    op.execute("ALTER TYPE delivery_status RENAME TO delivery_status_old")
    op.execute(
        "CREATE TYPE delivery_status AS ENUM "
        "('pending', 'processing', 'sent', 'retry_wait', 'failed', 'blocked')"
    )
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN status DROP DEFAULT")
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN status TYPE delivery_status USING "
            "(CASE status::text WHEN 'skipped' THEN 'sent' ELSE status::text END)::delivery_status"
        )
        op.execute(f"ALTER TABLE {table} ALTER COLUMN status SET DEFAULT 'pending'")
    op.execute("DROP TYPE delivery_status_old")
    for name, table, columns, unique, condition in _INDEXES:
        op.create_index(name, table, columns, unique=unique, postgresql_where=sa.text(condition))
