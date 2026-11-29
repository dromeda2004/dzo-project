"""Store order price breakdown fields (epic4.task5).

Revision ID: 4a61e18d2bf0
Revises: f0b187048918
Create Date: 2026-11-26
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4a61e18d2bf0"
down_revision: str | None = "f0b187048918"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column(
            "delivery_fee",
            sa.Numeric(precision=10, scale=2),
            server_default="0.00",
            nullable=False,
        ),
    )
    op.add_column(
        "orders",
        sa.Column(
            "service_fee",
            sa.Numeric(precision=10, scale=2),
            server_default="0.00",
            nullable=False,
        ),
    )
    op.add_column(
        "orders",
        sa.Column(
            "tax",
            sa.Numeric(precision=10, scale=2),
            server_default="0.00",
            nullable=False,
        ),
    )
    op.add_column(
        "orders",
        sa.Column(
            "total",
            sa.Numeric(precision=10, scale=2),
            sa.Computed("subtotal + tip + delivery_fee + service_fee + tax", persisted=True),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("orders", "total")
    op.drop_column("orders", "tax")
    op.drop_column("orders", "service_fee")
    op.drop_column("orders", "delivery_fee")
