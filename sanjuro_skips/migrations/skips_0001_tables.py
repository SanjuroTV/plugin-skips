"""Intros & credits' tables

`skip_marks` holds, by file fingerprint, where an episode's intro and credits were found or set by hand.
`skip_series` lists the series it doesn't look in. The queue is the core's (`queue_jobs`).

Revision ID: skips_0001
Revises:
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op

revision = "skips_0001"
down_revision = None
branch_labels = ("skips",)
# No `depends_on` a core revision: a plugin's migrations run only once the core's are done.
depends_on = None


def upgrade():
    op.create_table(
        "skip_marks",
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("intro_start_s", sa.Float),
        sa.Column("intro_end_s", sa.Float),
        sa.Column("credits_start_s", sa.Float),
        sa.Column("intro_source", sa.String(16)),
        sa.Column("credits_source", sa.String(16)),
        sa.Column("intro_votes", sa.Integer, nullable=False),
        sa.Column("checked_at", sa.DateTime),
        sa.Column("algorithm", sa.Integer, nullable=False),
        sa.Column("edited_by", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("edited_at", sa.DateTime),
    )
    op.create_table(
        "skip_series",
        sa.Column("series_id", sa.Integer, sa.ForeignKey("series.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("off", sa.Boolean, nullable=False),
    )


def downgrade():
    op.drop_table("skip_series")
    op.drop_table("skip_marks")
