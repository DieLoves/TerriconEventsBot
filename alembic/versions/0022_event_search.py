"""Index the words of events for the search.

The expression must stay the same as ``EVENT_TEXT_VECTOR`` in the models: PostgreSQL uses
the index only for a query with an identical one.

Revision ID: 0022_event_search
Revises: 0021_reminder_key
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022_event_search"
down_revision: str | None = "0021_reminder_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VECTOR = (
    "to_tsvector('russian', translate((((title || ' ') || coalesce(description, '')) "
    "|| ' ') || coalesce(speaker, ''), 'Ёё', 'Ее'))"  # noqa: RUF001
)


def upgrade() -> None:
    op.create_index(
        "ix_event_localizations_search",
        "event_localizations",
        [sa.text(_VECTOR)],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_event_localizations_search", "event_localizations")
