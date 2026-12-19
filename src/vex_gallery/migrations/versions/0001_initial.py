"""Photos, cats, and which cats are in which photo.

Revision ID: 0001
Revises:
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "photos",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("key", sa.Text, nullable=False, unique=True),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("taken_on", sa.Date, nullable=False),
        sa.Column("width", sa.Integer, nullable=False),
        sa.Column("height", sa.Integer, nullable=False),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("photos_taken_on", "photos", ["taken_on", "id"])
    op.create_table(
        "cats",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("slug", sa.Text, nullable=False, unique=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("born", sa.Text),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("portrait_id", sa.BigInteger, sa.ForeignKey("photos.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_table(
        "photo_cats",
        sa.Column("photo_id", sa.BigInteger, sa.ForeignKey("photos.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cat_id", sa.BigInteger, sa.ForeignKey("cats.id", ondelete="CASCADE"), nullable=False),
        sa.PrimaryKeyConstraint("photo_id", "cat_id"),
    )
    op.create_index("photo_cats_cat_id", "photo_cats", ["cat_id"])


def downgrade() -> None:
    op.drop_table("photo_cats")
    op.drop_table("cats")
    op.drop_table("photos")
