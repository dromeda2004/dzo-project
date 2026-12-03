from datetime import UTC, datetime, time
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.main import app
from app.models import (
    Address,
    MenuItem,
    MenuItemModifier,
    ModifierOption,
    Order,
    OrderItem,
    Payment,
    Restaurant,
    RestaurantHours,
    User,
)
from app.models.enums import OrderStatus, PaymentStatus, RestaurantStaffRole
from app.services.payment_processor import (
    PaymentAuthorization,
    PaymentDeclinedError,
    get_payment_processor,
)
from tests.factories import add_staff, auth, create_restaurant, create_user


async def _checkout_setup(
    db: AsyncSession,
    *,
    customer_email: str = "checkout@example.com",
) -> tuple[User, User, Restaurant, Address, MenuItem]:
    customer = await create_user(db, email=customer_email)
    restaurant = await create_restaurant(db, "Checkout Kitchen")
    staff = await create_user(db, email="checkout-staff@example.com")
    await add_staff(db, staff, restaurant, RestaurantStaffRole.STAFF)
    db.add_all(
        RestaurantHours(
            restaurant_id=restaurant.id, day_of_week=day, opens_at=time(0), closes_at=time(0)
        )
        for day in range(7)
    )
    address = Address(
        user_id=customer.id,
        line1="100 Main St",
        city="Houston",
        state="TX",
        postal_code="77072",
    )
    item = MenuItem(
        restaurant_id=restaurant.id,
        name="Pilot Burger",
        price=Decimal("10.00"),
        modifiers=[
            MenuItemModifier(
                name="Size",
                min_selections=1,
                max_selections=1,
                options=[
                    ModifierOption(name="Regular", price_delta=Decimal("0.00")),
                    ModifierOption(name="Large", price_delta=Decimal("2.00")),
                ],
            )
        ],
    )
    db.add_all([address, item])
    await db.flush()
    return customer, staff, restaurant, address, item


def _checkout_json(
    address: Address, item: MenuItem, *, quoted_total: str = "28.98"
) -> dict[str, object]:
    return {
        "delivery_address_id": address.id,
        "quoted_total": quoted_total,
        "items": [
            {
                "menu_item_id": item.id,
                "quantity": 2,
                "modifier_option_ids": [item.modifiers[0].options[1].id],
            }
        ],
        "tip": "3.00",
    }


async def test_checkout_creates_placed_order_with_current_price_and_snapshots(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, staff, restaurant, address, item = await _checkout_setup(db_session)
    large_option_id = item.modifiers[0].options[1].id
    item.name = "Current Burger Name"
    item.price = Decimal("12.00")
    await db_session.flush()

    response = await client.post(
        f"/food/restaurants/{restaurant.id}/orders",
        headers={**auth(customer), "Idempotency-Key": "checkout-test-001"},
        json=_checkout_json(address, item, quoted_total="33.31"),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == OrderStatus.PLACED.value
    assert body["delivery_address_id"] == address.id
    assert body["items"] == [
        {
            "menu_item_id": item.id,
            "name": "Current Burger Name",
            "quantity": 2,
            "unit_price": "14.00",
            "line_total": "28.00",
            "selected_modifiers": {
                "Size": [
                    {
                        "id": large_option_id,
                        "name": "Large",
                        "price_delta": "2.00",
                    }
                ]
            },
        }
    ]
    assert body["subtotal"] == "28.00"
    assert body["tax"] == "2.31"
    assert body["total"] == "33.31"

    order = await db_session.get(Order, body["id"])
    assert order is not None
    assert order.status == OrderStatus.PLACED
    assert order.idempotency_key == "checkout-test-001"
    saved_item = await db_session.scalar(select(OrderItem).where(OrderItem.order_id == order.id))
    assert saved_item is not None
    assert saved_item.name_at_order_time == "Current Burger Name"

    payment = await db_session.scalar(select(Payment).where(Payment.order_id == order.id))
    assert payment is not None
    assert payment.status == PaymentStatus.AUTHORIZED
    assert payment.total_amount == Decimal("33.31")
    assert payment.tax_amount == Decimal("2.31")
    assert payment.platform_amount is None
    assert payment.restaurant_amount is None
    assert payment.driver_amount is None

    item.name = "Renamed after checkout"
    await db_session.flush()
    detail = await client.get(
        f"/restaurants/{restaurant.id}/orders/{body['id']}",
        headers=auth(staff),
    )
    assert detail.status_code == 200
    assert detail.json()["items"][0]["name"] == "Current Burger Name"

    inbox = await client.get(
        f"/restaurants/{restaurant.id}/orders",
        headers=auth(staff),
    )
    assert inbox.status_code == 200
    assert any(order_row["id"] == body["id"] for order_row in inbox.json()["orders"])


async def test_checkout_is_idempotent_and_rejects_reuse_with_different_body(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, _, restaurant, address, item = await _checkout_setup(db_session)
    headers = {**auth(customer), "Idempotency-Key": "checkout-test-002"}
    request = _checkout_json(address, item)
    first = await client.post(
        f"/food/restaurants/{restaurant.id}/orders", headers=headers, json=request
    )
    replay = await client.post(
        f"/food/restaurants/{restaurant.id}/orders", headers=headers, json=request
    )
    changed = {**request, "tip": "4.00", "quoted_total": "29.98"}
    conflict = await client.post(
        f"/food/restaurants/{restaurant.id}/orders", headers=headers, json=changed
    )

    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert conflict.status_code == 409
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Order).where(Order.customer_id == customer.id)
        )
        == 1
    )
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(Payment)
            .join(Order)
            .where(Order.customer_id == customer.id)
        )
        == 1
    )


async def test_checkout_rejects_a_quote_if_current_menu_price_changed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, _, restaurant, address, item = await _checkout_setup(db_session)
    request = _checkout_json(address, item)
    quote_response = await client.post(
        f"/food/restaurants/{restaurant.id}/quote",
        headers=auth(customer),
        json={"items": request["items"], "tip": request["tip"]},
    )
    assert quote_response.status_code == 200
    request["quoted_total"] = quote_response.json()["total"]
    item.price = Decimal("11.00")
    await db_session.flush()

    response = await client.post(
        f"/food/restaurants/{restaurant.id}/orders",
        headers={**auth(customer), "Idempotency-Key": "checkout-test-price-change"},
        json=request,
    )

    assert response.status_code == 409
    assert "request a new quote" in response.json()["error"]["message"]
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Order).where(Order.customer_id == customer.id)
        )
        == 0
    )


@pytest.mark.parametrize("paused", [False, True])
async def test_checkout_rejects_closed_or_paused_restaurant(
    client: AsyncClient, db_session: AsyncSession, paused: bool
) -> None:
    customer, _, restaurant, address, item = await _checkout_setup(
        db_session, customer_email=f"checkout-paused-{paused}@example.com"
    )
    if paused:
        restaurant.orders_paused_at = datetime.now(UTC)
    else:
        await db_session.execute(
            delete(RestaurantHours).where(RestaurantHours.restaurant_id == restaurant.id)
        )
    await db_session.flush()

    response = await client.post(
        f"/food/restaurants/{restaurant.id}/orders",
        headers={**auth(customer), "Idempotency-Key": f"closed-checkout-{paused}"},
        json=_checkout_json(address, item),
    )

    assert response.status_code == 409
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Order).where(Order.customer_id == customer.id)
        )
        == 0
    )


async def test_checkout_rejects_another_customers_address(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, _, restaurant, _, item = await _checkout_setup(db_session)
    other_customer = await create_user(db_session, email="other-address@example.com")
    other_address = Address(
        user_id=other_customer.id,
        line1="200 Main St",
        city="Houston",
        state="TX",
        postal_code="77072",
    )
    db_session.add(other_address)
    await db_session.flush()

    response = await client.post(
        f"/food/restaurants/{restaurant.id}/orders",
        headers={**auth(customer), "Idempotency-Key": "checkout-test-003"},
        json=_checkout_json(other_address, item),
    )

    assert response.status_code == 404
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Order).where(Order.customer_id == customer.id)
        )
        == 0
    )


class _DecliningProcessor:
    async def authorize(self, amount: Decimal, *, idempotency_key: str) -> PaymentAuthorization:
        raise PaymentDeclinedError


async def test_checkout_declined_payment_creates_no_order_or_payment(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, _, restaurant, address, item = await _checkout_setup(db_session)
    app.dependency_overrides[get_payment_processor] = lambda: _DecliningProcessor()

    response = await client.post(
        f"/food/restaurants/{restaurant.id}/orders",
        headers={**auth(customer), "Idempotency-Key": "checkout-test-004"},
        json=_checkout_json(address, item),
    )

    assert response.status_code == 402
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Order).where(Order.customer_id == customer.id)
        )
        == 0
    )
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(OrderItem)
            .join(Order)
            .where(Order.customer_id == customer.id)
        )
        == 0
    )
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(Payment)
            .join(Order)
            .where(Order.customer_id == customer.id)
        )
        == 0
    )


async def test_checkout_fails_closed_outside_development(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, _, restaurant, address, item = await _checkout_setup(db_session)
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, app_env="production")

    response = await client.post(
        f"/food/restaurants/{restaurant.id}/orders",
        headers={**auth(customer), "Idempotency-Key": "checkout-test-005"},
        json=_checkout_json(address, item),
    )

    assert response.status_code == 503
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Order).where(Order.customer_id == customer.id)
        )
        == 0
    )
