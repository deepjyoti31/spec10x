"""Backfill interview signal dates from the interview instead of processing time

Interview signals were dated by insights.created_at, which re-analysis resets
to now. Re-date existing rows the way app.services.signals.interview_occurred_at
dates new ones: the synced meeting's date, else the interview's created_at.

Revision ID: c5e1b7d3f9a4
Revises: a4b8c2d9e1f7
Create Date: 2026-12-23 09:00:00.000000
"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c5e1b7d3f9a4"
down_revision: Union[str, None] = "a4b8c2d9e1f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _parse_meeting_date(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def upgrade() -> None:
    bind = op.get_bind()

    # Parsed here, not cast in SQL, so one malformed date falls back to
    # created_at instead of aborting the migration.
    rows = bind.execute(
        sa.text(
            "SELECT id, metadata->>'meeting_date' AS meeting_date FROM interviews "
            "WHERE metadata->>'meeting_date' IS NOT NULL"
        )
    )
    meetings = [
        (str(row.id), meeting_at)
        for row in rows
        if (meeting_at := _parse_meeting_date(row.meeting_date)) is not None
    ]

    bind.execute(
        sa.text(
            """
            UPDATE signals AS s
            SET occurred_at = COALESCE(m.meeting_at, i.created_at)
            FROM insights AS n
            JOIN interviews AS i ON i.id = n.interview_id
            LEFT JOIN unnest(
                CAST(:interview_ids AS uuid[]), CAST(:meeting_dates AS timestamptz[])
            ) AS m(interview_id, meeting_at) ON m.interview_id = i.id
            WHERE s.provider = 'native_upload'
              AND s.native_entity_type = 'insight'
              AND s.native_entity_id = n.id
              AND s.occurred_at <> COALESCE(m.meeting_at, i.created_at)
            """
        ),
        {
            "interview_ids": [interview_id for interview_id, _ in meetings],
            "meeting_dates": [meeting_at for _, meeting_at in meetings],
        },
    )


def downgrade() -> None:
    # insights.created_at is exactly what the previous rule stored.
    op.execute(
        """
        UPDATE signals AS s
        SET occurred_at = n.created_at
        FROM insights AS n
        WHERE s.provider = 'native_upload'
          AND s.native_entity_type = 'insight'
          AND s.native_entity_id = n.id
          AND s.occurred_at <> n.created_at
        """
    )
