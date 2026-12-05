"""Customer order history and tracking (epic4.task7)."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models import DriverProfile, Order, OrderItem, User
from app.schemas.order import CustomerOrderDetailOut, CustomerOrderListOut, CustomerOrderSummaryOut
from app.services.customer_cancellation import cancel_customer_order
from app.services.payment_processor import PaymentProcessor, get_payment_processor

router = APIRouter(prefix="/me/orders", tags=["customer orders"])

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100


@router.get("", response_model=CustomerOrderListOut)
async def list_my_orders(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    before: int | None = Query(
        None,
        ge=1,
        description="Only orders older than this order id (the previous page's next_before).",
    ),
) -> CustomerOrderListOut:
    query = (
        select(Order)
        .options(selectinload(Order.restaurant), selectinload(Order.items))
        .where(Order.customer_id == user.id)
        .order_by(Order.id.desc())
        .limit(limit + 1)
    )
    if before is not None:
        query = query.where(Order.id < before)
    orders = list(await db.scalars(query))

    has_more = len(orders) > limit
    page = orders[:limit]
    return CustomerOrderListOut(
        orders=[CustomerOrderSummaryOut.of(order) for order in page],
        next_before=page[-1].id if has_more else None,
    )


@router.get("/{order_id}", response_model=CustomerOrderDetailOut)
async def get_my_order(
    order_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CustomerOrderDetailOut:
    order = await db.scalar(
        select(Order)
        .options(
            selectinload(Order.restaurant),
            selectinload(Order.items).selectinload(OrderItem.menu_item),
            selectinload(Order.driver).selectinload(DriverProfile.user),
        )
        .where(Order.id == order_id, Order.customer_id == user.id)
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    return CustomerOrderDetailOut.of(order)


@router.post("/{order_id}/cancel", response_model=CustomerOrderDetailOut)
async def cancel_my_order(
    order_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    payment_processor: PaymentProcessor = Depends(get_payment_processor),
) -> CustomerOrderDetailOut:
    return await cancel_customer_order(
        db,
        customer_id=user.id,
        order_id=order_id,
        payment_processor=payment_processor,
    )
