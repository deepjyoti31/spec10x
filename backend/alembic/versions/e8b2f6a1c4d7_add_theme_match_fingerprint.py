"""Add workspaces.theme_match_fingerprint

Lets page loads skip re-matching external signals when neither the themes nor
the signals changed. NULL means "match on the next read", so existing
workspaces need no backfill.

Revision ID: e8b2f6a1c4d7
Revises: c5e1b7d3f9a4
Create Date: 2026-12-23 11:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e8b2f6a1c4d7"
down_revision: Union[str, None] = "c5e1b7d3f9a4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "workspaces",
        sa.Column("theme_match_fingerprint", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("workspaces", "theme_match_fingerprint")
