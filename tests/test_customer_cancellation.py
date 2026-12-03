from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.main import app
from app.models import Address, Order, Payment, Restaurant, User
from app.models.enums import CancellationReason, OrderStatus, PaymentStatus, RestaurantStaffRole
from app.services.order_lifecycle import transition
from app.services.payment_processor import (
    PaymentAuthorization,
    PaymentVoidError,
    get_payment_processor,
)
from tests.factories import add_staff, auth, create_restaurant, create_user


class _RecordingProcessor:
    def __init__(self) -> None:
        self.void_calls: list[tuple[str, str]] = []

    async def authorize(self, amount: Decimal, *, idempotency_key: str) -> PaymentAuthorization:
        raise AssertionError("Cancellation must not authorize payment")

    async def void(self, payment_intent_id: str, *, idempotency_key: str) -> None:
        self.void_calls.append((payment_intent_id, idempotency_key))


class _FailingVoidProcessor(_RecordingProcessor):
    async def void(self, payment_intent_id: str, *, idempotency_key: str) -> None:
        raise PaymentVoidError("processor unavailable")


async def _checkout_order(
    db: AsyncSession, *, status: OrderStatus = OrderStatus.PLACED
) -> tuple[User, User, Restaurant, Order, Payment]:
    customer = await create_user(db, email="cancel-customer@example.com")
    restaurant = await create_restaurant(db, "Cancellation Kitchen")
    staff = await create_user(db, email="cancel-staff@example.com")
    await add_staff(db, staff, restaurant, RestaurantStaffRole.STAFF)
    address = Address(
        user_id=customer.id,
        line1="100 Main St",
        city="Houston",
        state="TX",
        postal_code="77072",
    )
    db.add(address)
    await db.flush()
    order = Order(
        customer_id=customer.id,
        restaurant_id=restaurant.id,
        delivery_address_id=address.id,
        status=status,
        subtotal=Decimal("10.00"),
        tip=Decimal("2.00"),
        delivery_fee=Decimal("0.00"),
        service_fee=Decimal("0.00"),
        tax=Decimal("0.83"),
    )
    db.add(order)
    await db.flush()
    payment = Payment(
        order_id=order.id,
        processor_payment_intent_id=f"pi-cancel-{order.id}",
        status=PaymentStatus.AUTHORIZED,
        total_amount=Decimal("12.83"),
        tax_amount=Decimal("0.83"),
        platform_amount=None,
        restaurant_amount=None,
        driver_amount=None,
    )
    db.add(payment)
    await db.flush()
    return customer, staff, restaurant, order, payment


async def test_customer_cancellation_voids_payment_and_appears_in_merchant_inbox(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, staff, restaurant, order, payment = await _checkout_order(db_session)
    processor = _RecordingProcessor()
    app.dependency_overrides[get_payment_processor] = lambda: processor

    response = await client.post(f"/me/orders/{order.id}/cancel", headers=auth(customer))

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == OrderStatus.CANCELLED.value
    assert body["cancellation_reason"] == CancellationReason.CUSTOMER_CANCELLED.value
    assert body["cancelled_at"] is not None
    assert "cancellation_note" not in body
    assert processor.void_calls == [(payment.processor_payment_intent_id, f"order:{order.id}:void")]

    saved_payment = await db_session.scalar(select(Payment).where(Payment.id == payment.id))
    assert saved_payment is not None
    assert saved_payment.status == PaymentStatus.VOIDED

    inbox = await client.get(
        f"/restaurants/{restaurant.id}/orders",
        params={"status": OrderStatus.CANCELLED.value},
        headers=auth(staff),
    )
    assert inbox.status_code == 200
    assert inbox.json()["orders"][0]["id"] == order.id
    assert inbox.json()["orders"][0]["status"] == OrderStatus.CANCELLED.value

    retry = await client.post(f"/me/orders/{order.id}/cancel", headers=auth(customer))
    assert retry.status_code == 409
    assert len(processor.void_calls) == 1


@pytest.mark.parametrize(
    "order_status",
    [
        OrderStatus.ACKNOWLEDGED,
        OrderStatus.OPEN_FOR_CLAIM,
        OrderStatus.CLAIMED,
        OrderStatus.READY_TIME_SET,
        OrderStatus.PICKED_UP,
        OrderStatus.DELIVERED,
        OrderStatus.CANCELLED,
    ],
)
async def test_customer_cannot_cancel_after_placed(
    client: AsyncClient, db_session: AsyncSession, order_status: OrderStatus
) -> None:
    customer, _, _, order, payment = await _checkout_order(db_session)
    if order_status == OrderStatus.CANCELLED:
        await transition(
            db_session,
            order,
            OrderStatus.CANCELLED,
            cancellation_reason=CancellationReason.TOO_BUSY,
        )
    else:
        order.status = order_status
        await db_session.flush()
    processor = _RecordingProcessor()
    app.dependency_overrides[get_payment_processor] = lambda: processor

    response = await client.post(f"/me/orders/{order.id}/cancel", headers=auth(customer))

    assert response.status_code == 409
    assert processor.void_calls == []
    assert payment.status == PaymentStatus.AUTHORIZED


async def test_customer_cannot_cancel_another_customers_order(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, _, _, order, _ = await _checkout_order(db_session)
    other_customer = await create_user(db_session, email="not-order-owner@example.com")
    processor = _RecordingProcessor()
    app.dependency_overrides[get_payment_processor] = lambda: processor

    response = await client.post(f"/me/orders/{order.id}/cancel", headers=auth(other_customer))

    assert response.status_code == 404
    assert processor.void_calls == []


async def test_failed_payment_void_leaves_order_and_payment_authorized(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, _, _, order, payment = await _checkout_order(db_session)
    app.dependency_overrides[get_payment_processor] = lambda: _FailingVoidProcessor()

    response = await client.post(f"/me/orders/{order.id}/cancel", headers=auth(customer))

    assert response.status_code == 502
    assert "order remains placed" in response.json()["error"]["message"]
    saved_order = await db_session.get(Order, order.id)
    saved_payment = await db_session.get(Payment, payment.id)
    assert saved_order is not None and saved_order.status == OrderStatus.PLACED
    assert saved_payment is not None and saved_payment.status == PaymentStatus.AUTHORIZED


async def test_customer_cancellation_fails_closed_outside_test_environments(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, _, _, order, _ = await _checkout_order(db_session)
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, app_env="production")

    response = await client.post(f"/me/orders/{order.id}/cancel", headers=auth(customer))

    assert response.status_code == 503
    saved_order = await db_session.get(Order, order.id)
    assert saved_order is not None and saved_order.status == OrderStatus.PLACED


async def test_customer_cancellation_requires_authentication(client: AsyncClient) -> None:
    response = await client.post("/me/orders/1/cancel")
    assert response.status_code == 401
