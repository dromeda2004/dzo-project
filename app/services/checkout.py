"""Order creation for customer checkout (epic4.task6)."""

import hashlib
import json
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings
from app.models import Address, MenuItem, Order, OrderItem, Payment, Restaurant
from app.models.enums import OrderStatus, PaymentStatus
from app.schemas.food import (
    CheckoutItemOut,
    CheckoutRequest,
    CheckoutResponse,
    QuoteRequest,
)
from app.services.availability import is_accepting_orders, load_windows
from app.services.menu import ITEM_TREE
from app.services.payment_processor import PaymentDeclinedError, PaymentProcessor
from app.services.pricing import calculate_quote


def _request_fingerprint(restaurant_id: int, payload: CheckoutRequest) -> str:
    canonical = {
        "restaurant_id": restaurant_id,
        **payload.model_dump(mode="json"),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


async def _find_idempotent_order(
    db: AsyncSession, customer_id: int, idempotency_key: str
) -> Order | None:
    return await db.scalar(
        select(Order)
        .options(selectinload(Order.items).selectinload(OrderItem.menu_item))
        .where(Order.customer_id == customer_id, Order.idempotency_key == idempotency_key)
        .execution_options(populate_existing=True)
    )


def _response_for_order(order: Order) -> CheckoutResponse:
    return CheckoutResponse(
        id=order.id,
        status=order.status,
        created_at=order.created_at,
        delivery_address_id=order.delivery_address_id,
        items=[
            CheckoutItemOut(
                menu_item_id=item.menu_item_id,
                name=item.name_at_order_time or item.menu_item.name,
                quantity=item.quantity,
                unit_price=item.price_at_order_time,
                line_total=item.price_at_order_time * item.quantity,
                selected_modifiers=item.selected_modifiers,
            )
            for item in sorted(order.items, key=lambda row: row.id)
        ],
        subtotal=order.subtotal,
        tip=order.tip,
        delivery_fee=order.delivery_fee,
        service_fee=order.service_fee,
        tax=order.tax,
        total=order.total,
    )


def _return_existing(
    order: Order | None,
    restaurant_id: int,
    request_hash: str,
) -> CheckoutResponse | None:
    if order is None:
        return None
    if order.restaurant_id != restaurant_id or order.idempotency_request_hash != request_hash:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key was already used for a different checkout request",
        )
    return _response_for_order(order)


async def place_order(
    db: AsyncSession,
    *,
    customer_id: int,
    restaurant_id: int,
    idempotency_key: str,
    payload: CheckoutRequest,
    settings: Settings,
    payment_processor: PaymentProcessor,
) -> CheckoutResponse:
    request_hash = _request_fingerprint(restaurant_id, payload)

    existing = _return_existing(
        await _find_idempotent_order(db, customer_id, idempotency_key),
        restaurant_id,
        request_hash,
    )
    if existing is not None:
        return existing

    # Serializes checkouts with order pausing/hours updates and same-restaurant
    # retries, so a duplicate key observes the committed order before authorizing.
    restaurant = await db.scalar(
        select(Restaurant)
        .where(Restaurant.id == restaurant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if restaurant is None or not restaurant.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Restaurant not found")

    existing = _return_existing(
        await _find_idempotent_order(db, customer_id, idempotency_key),
        restaurant_id,
        request_hash,
    )
    if existing is not None:
        return existing

    windows = (await load_windows(db, [restaurant_id]))[restaurant_id]
    if not is_accepting_orders(restaurant, windows, datetime.now(UTC)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Restaurant is not accepting orders right now",
        )

    address = await db.scalar(
        select(Address)
        .where(
            Address.id == payload.delivery_address_id,
            Address.user_id == customer_id,
            Address.is_archived.is_(False),
        )
        .with_for_update()
    )
    if address is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Address not found")

    item_ids = {line.menu_item_id for line in payload.items}
    menu_items = list(
        await db.scalars(
            select(MenuItem)
            .options(ITEM_TREE)
            .where(MenuItem.id.in_(item_ids))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    items_by_id = {item.id: item for item in menu_items}
    quote_payload = QuoteRequest(items=payload.items, tip=payload.tip)
    quote = calculate_quote(restaurant_id, quote_payload, items_by_id, settings)
    if quote.total != payload.quoted_total:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Menu prices or checkout fees changed; request a new quote",
        )

    processor_key = f"customer:{customer_id}:{idempotency_key}"
    try:
        authorization = await payment_processor.authorize(
            quote.total, idempotency_key=processor_key
        )
    except PaymentDeclinedError as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Payment authorization was declined",
        ) from exc

    order = Order(
        customer_id=customer_id,
        restaurant_id=restaurant_id,
        delivery_address_id=address.id,
        idempotency_key=idempotency_key,
        idempotency_request_hash=request_hash,
        status=OrderStatus.PLACED,
        subtotal=quote.subtotal,
        tip=quote.tip,
        delivery_fee=quote.delivery_fee,
        service_fee=quote.service_fee,
        tax=quote.tax,
        items=[
            OrderItem(
                menu_item_id=line.menu_item_id,
                name_at_order_time=line.name,
                quantity=line.quantity,
                price_at_order_time=line.unit_price,
                selected_modifiers={
                    group.name: [
                        {
                            "id": option.id,
                            "name": option.name,
                            "price_delta": str(option.price_delta),
                        }
                        for option in group.options
                    ]
                    for group in line.modifiers
                }
                or None,
            )
            for line in quote.items
        ],
    )
    db.add(order)
    try:
        await db.flush()
        db.add(
            Payment(
                order_id=order.id,
                processor_payment_intent_id=authorization.payment_intent_id,
                status=PaymentStatus.AUTHORIZED,
                total_amount=quote.total,
                tax_amount=quote.tax,
                platform_amount=None,
                restaurant_amount=None,
                driver_amount=None,
            )
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = _return_existing(
            await _find_idempotent_order(db, customer_id, idempotency_key),
            restaurant_id,
            request_hash,
        )
        if existing is not None:
            return existing
        raise

    saved_order = await _find_idempotent_order(db, customer_id, idempotency_key)
    return _response_for_order(saved_order or order)
