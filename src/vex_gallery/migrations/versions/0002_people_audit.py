"""Who may do what, who added each photo, and the audit log.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from vex_platform import migrations

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "people",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("login", sa.Text, nullable=False),
        sa.Column("upload", sa.Boolean, nullable=False),
        sa.Column("cats", sa.Boolean, nullable=False),
        sa.Column("moderate", sa.Boolean, nullable=False),
        sa.Column("comment", sa.Boolean, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "names",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("login", sa.Text, nullable=False),
        sa.Column("display_name", sa.Text, nullable=False),
    )
    op.add_column("photos", sa.Column("added_by", sa.Text))
    migrations.apply(op, migrations.audit_sql(1))


def downgrade() -> None:
    op.drop_table("audit_log")
    op.drop_column("photos", "added_by")
    op.drop_table("names")
    op.drop_table("people")
