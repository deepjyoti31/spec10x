"""Add theme aliases and merge suggestions

Revision ID: b3d9e5c7a1f2
Revises: e8b2f6a1c4d7
Create Date: 2026-12-23 14:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "b3d9e5c7a1f2"
down_revision: Union[str, None] = "e8b2f6a1c4d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _reference(column: str, target: str) -> sa.Column:
    return sa.Column(
        column,
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey(target, ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "theme_aliases",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _reference("user_id", "users.id"),
        _reference("theme_id", "themes.id"),
        sa.Column("name", sa.String(length=512), nullable=False),
        sa.Column("name_key", sa.String(length=512), nullable=False),
        sa.UniqueConstraint("user_id", "name_key", name="uq_theme_aliases_user_key"),
    )
    op.create_index("ix_theme_aliases_theme_id", "theme_aliases", ["theme_id"])

    op.create_table(
        "theme_merge_suggestions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _reference("user_id", "users.id"),
        _reference("theme_a_id", "themes.id"),
        _reference("theme_b_id", "themes.id"),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("is_dismissed", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "theme_a_id", "theme_b_id", name="uq_theme_merge_suggestions_pair"
        ),
    )
    op.create_index(
        "ix_theme_merge_suggestions_user_id", "theme_merge_suggestions", ["user_id"]
    )
    op.create_index(
        "ix_theme_merge_suggestions_theme_b_id", "theme_merge_suggestions", ["theme_b_id"]
    )

    op.add_column(
        "workspaces",
        sa.Column("merge_check_fingerprint", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("workspaces", "merge_check_fingerprint")
    op.drop_table("theme_merge_suggestions")
    op.drop_table("theme_aliases")
