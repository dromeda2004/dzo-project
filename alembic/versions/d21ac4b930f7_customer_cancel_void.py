"""customer cancellation reason and voided payment status (epic4.task8)

Revision ID: d21ac4b930f7
Revises: 9c2a8f3d71b4
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d21ac4b930f7"
down_revision: str | None = "9c2a8f3d71b4"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

CANCELLATION_REASONS_BEFORE = (
    "ITEM_UNAVAILABLE",
    "CANNOT_FULFILL_REQUEST",
    "TOO_BUSY",
    "CLOSING",
    "OTHER",
)
PAYMENT_STATUSES_BEFORE = ("PENDING", "CAPTURED", "REFUNDED", "FAILED", "AUTHORIZED")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE cancellation_reason ADD VALUE IF NOT EXISTS 'CUSTOMER_CANCELLED'")
        op.execute("ALTER TYPE payment_status ADD VALUE IF NOT EXISTS 'VOIDED'")


def downgrade() -> None:
    customer_cancelled = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM orders WHERE cancellation_reason = 'CUSTOMER_CANCELLED'")
    )
    if customer_cancelled:
        raise RuntimeError(
            f"{customer_cancelled} customer-cancelled order(s) exist; resolve them before "
            "downgrading."
        )

    voided = op.get_bind().scalar(sa.text("SELECT count(*) FROM payments WHERE status = 'VOIDED'"))
    if voided:
        raise RuntimeError(f"{voided} voided payment(s) exist; resolve them before downgrading.")

    op.execute("ALTER TYPE cancellation_reason RENAME TO cancellation_reason_old")
    sa.Enum(*CANCELLATION_REASONS_BEFORE, name="cancellation_reason").create(op.get_bind())
    op.execute(
        "ALTER TABLE orders ALTER COLUMN cancellation_reason TYPE cancellation_reason "
        "USING cancellation_reason::text::cancellation_reason"
    )
    op.execute("DROP TYPE cancellation_reason_old")

    op.execute("ALTER TYPE payment_status RENAME TO payment_status_old")
    sa.Enum(*PAYMENT_STATUSES_BEFORE, name="payment_status").create(op.get_bind())
    op.execute(
        "ALTER TABLE payments ALTER COLUMN status TYPE payment_status "
        "USING status::text::payment_status"
    )
    op.execute("DROP TYPE payment_status_old")
