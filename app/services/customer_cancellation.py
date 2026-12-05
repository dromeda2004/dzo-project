"""Customer cancellation and authorization voiding (epic4.task8)."""

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import DriverProfile, Order, OrderItem, Payment
from app.models.enums import CancellationReason, OrderStatus, PaymentStatus
from app.schemas.order import CustomerOrderDetailOut
from app.services.order_lifecycle import transition
from app.services.payment_processor import PaymentProcessor, PaymentVoidError


async def cancel_customer_order(
    db: AsyncSession,
    *,
    customer_id: int,
    order_id: int,
    payment_processor: PaymentProcessor,
) -> CustomerOrderDetailOut:
    order = await db.scalar(
        select(Order)
        .options(selectinload(Order.payment))
        .where(Order.id == order_id, Order.customer_id == customer_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    if order.status != OrderStatus.PLACED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only placed orders can be cancelled by the customer",
        )

    payment: Payment | None = order.payment
    if payment is not None and payment.status == PaymentStatus.AUTHORIZED:
        try:
            await payment_processor.void(
                payment.processor_payment_intent_id,
                idempotency_key=f"order:{order.id}:void",
            )
        except PaymentVoidError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Payment authorization could not be voided; the order remains placed",
            ) from exc
        payment.status = PaymentStatus.VOIDED
    elif payment is not None and payment.status != PaymentStatus.VOIDED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The payment authorization is not in a state that can be voided",
        )

    await transition(
        db,
        order,
        OrderStatus.CANCELLED,
        cancellation_reason=CancellationReason.CUSTOMER_CANCELLED,
    )
    await db.commit()

    saved_order = await db.scalar(
        select(Order)
        .options(
            selectinload(Order.restaurant),
            selectinload(Order.items).selectinload(OrderItem.menu_item),
            selectinload(Order.driver).selectinload(DriverProfile.user),
        )
        .where(Order.id == order_id, Order.customer_id == customer_id)
    )
    if saved_order is None:
        raise RuntimeError("Cancelled order disappeared after commit")
    return CustomerOrderDetailOut.of(saved_order)
