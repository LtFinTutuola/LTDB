"""add_has_ean_to_brands

Revision ID: a8b9c0d1e2f3
Revises: f7a8b9c0d1e2
Create Date: 2026-12-11 19:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a8b9c0d1e2f3"
down_revision: Union[str, Sequence[str], None] = "f7a8b9c0d1e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add has_ean boolean flag to brands table (default True, False for The Bridge)."""
    with op.batch_alter_table("brands", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "has_ean",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
            )
        )

    op.execute(
        sa.text(
            "UPDATE brands SET has_ean = 0 WHERE LOWER(TRIM(name)) = 'the bridge'"
        )
    )


def downgrade() -> None:
    """Remove has_ean column from brands table."""
    with op.batch_alter_table("brands", schema=None) as batch_op:
        batch_op.drop_column("has_ean")

