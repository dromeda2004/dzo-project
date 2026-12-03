"""Checkout idempotency, item-name snapshots and authorized payments (epic4.task6).

Revision ID: 9c2a8f3d71b4
Revises: 4a61e18d2bf0
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9c2a8f3d71b4"
down_revision: str | None = "4a61e18d2bf0"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

PAYMENT_STATUSES_BEFORE = ("PENDING", "CAPTURED", "REFUNDED", "FAILED")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE payment_status ADD VALUE IF NOT EXISTS 'AUTHORIZED'")

    op.add_column("orders", sa.Column("idempotency_key", sa.String(length=255), nullable=True))
    op.add_column(
        "orders", sa.Column("idempotency_request_hash", sa.String(length=64), nullable=True)
    )
    op.create_check_constraint(
        "ck_orders_idempotency_pair",
        "orders",
        "(idempotency_key IS NULL) = (idempotency_request_hash IS NULL)",
    )
    op.create_unique_constraint(
        "uq_orders_customer_idempotency_key", "orders", ["customer_id", "idempotency_key"]
    )
    op.add_column(
        "order_items", sa.Column("name_at_order_time", sa.String(length=255), nullable=True)
    )

    for column in ("platform_amount", "restaurant_amount", "driver_amount"):
        op.alter_column("payments", column, existing_type=sa.Numeric(10, 2), nullable=True)


def downgrade() -> None:
    authorized = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM payments WHERE status = 'AUTHORIZED'")
    )
    if authorized:
        raise RuntimeError(
            f"{authorized} authorized payment(s) exist; resolve them before downgrading."
        )

    null_allocations = op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM payments WHERE platform_amount IS NULL "
            "OR restaurant_amount IS NULL OR driver_amount IS NULL"
        )
    )
    if null_allocations:
        raise RuntimeError(
            f"{null_allocations} payment(s) have unallocated splits; resolve them before "
            "downgrading."
        )

    for column in ("platform_amount", "restaurant_amount", "driver_amount"):
        op.alter_column("payments", column, existing_type=sa.Numeric(10, 2), nullable=False)

    op.drop_column("order_items", "name_at_order_time")
    op.drop_constraint("uq_orders_customer_idempotency_key", "orders", type_="unique")
    op.drop_constraint("ck_orders_idempotency_pair", "orders", type_="check")
    op.drop_column("orders", "idempotency_request_hash")
    op.drop_column("orders", "idempotency_key")

    op.execute("ALTER TYPE payment_status RENAME TO payment_status_old")
    sa.Enum(*PAYMENT_STATUSES_BEFORE, name="payment_status").create(op.get_bind())
    op.execute(
        "ALTER TABLE payments ALTER COLUMN status TYPE payment_status "
        "USING status::text::payment_status"
    )
    op.execute("DROP TYPE payment_status_old")
