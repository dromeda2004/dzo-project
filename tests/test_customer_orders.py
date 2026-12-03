from datetime import UTC, datetime, timedelta
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Address, MenuItem, Order, OrderItem, Restaurant, User
from app.models.enums import CancellationReason, OrderStatus, RestaurantStaffRole
from app.services.order_lifecycle import transition
from tests.factories import add_staff, auth, create_driver, create_restaurant, create_user


async def _customer_context(db: AsyncSession, *, email: str) -> tuple[User, Restaurant, Address]:
    user = await create_user(db, email=email)
    restaurant = await create_restaurant(db, f"Orders for {email}")
    address = Address(
        user_id=user.id,
        line1="1 Test St",
        city="Houston",
        state="TX",
        postal_code="77072",
    )
    db.add(address)
    await db.flush()
    return user, restaurant, address


async def _create_order(
    db: AsyncSession,
    user: User,
    restaurant: Restaurant,
    address: Address,
    *,
    status: OrderStatus = OrderStatus.PLACED,
    subtotal: Decimal = Decimal("10.00"),
    tip: Decimal = Decimal("0.00"),
    delivery_fee: Decimal = Decimal("0.00"),
    service_fee: Decimal = Decimal("0.00"),
    tax: Decimal = Decimal("0.00"),
) -> Order:
    order = Order(
        customer_id=user.id,
        restaurant_id=restaurant.id,
        delivery_address_id=address.id,
        status=status,
        subtotal=subtotal,
        tip=tip,
        delivery_fee=delivery_fee,
        service_fee=service_fee,
        tax=tax,
    )
    db.add(order)
    await db.flush()
    return order


async def test_customer_order_list_is_scoped_and_pages_by_id(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, restaurant, address = await _customer_context(
        db_session, email="history-customer@example.com"
    )
    other, other_restaurant, other_address = await _customer_context(
        db_session, email="history-other@example.com"
    )
    first = await _create_order(db_session, customer, restaurant, address)
    await _create_order(db_session, other, other_restaurant, other_address)
    second = await _create_order(db_session, customer, restaurant, address)
    third = await _create_order(db_session, customer, restaurant, address)

    first_page = await client.get("/me/orders", params={"limit": 2}, headers=auth(customer))
    assert first_page.status_code == 200
    body = first_page.json()
    assert [row["id"] for row in body["orders"]] == [third.id, second.id]
    assert body["next_before"] == second.id
    assert body["orders"][0]["restaurant_name"] == restaurant.name
    assert body["orders"][0]["total"] == "10.00"

    next_page = await client.get(
        "/me/orders",
        params={"limit": 2, "before": body["next_before"]},
        headers=auth(customer),
    )
    assert [row["id"] for row in next_page.json()["orders"]] == [first.id]
    assert next_page.json()["next_before"] is None


async def test_customer_order_detail_shows_tracking_and_order_snapshots(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, restaurant, address = await _customer_context(
        db_session, email="tracking-customer@example.com"
    )
    order = await _create_order(
        db_session,
        customer,
        restaurant,
        address,
        subtotal=Decimal("12.50"),
        tip=Decimal("2.00"),
        delivery_fee=Decimal("1.25"),
        service_fee=Decimal("0.50"),
        tax=Decimal("1.03"),
    )
    item = MenuItem(restaurant_id=restaurant.id, name="New menu name", price=Decimal("99.00"))
    db_session.add(item)
    await db_session.flush()
    db_session.add(
        OrderItem(
            order_id=order.id,
            menu_item_id=item.id,
            name_at_order_time="Burger at checkout",
            quantity=1,
            price_at_order_time=Decimal("12.50"),
            selected_modifiers={"Size": [{"name": "Large", "price_delta": "2.50"}]},
        )
    )
    driver = await create_driver(db_session, email="tracking-driver@example.com")
    driver_user = await db_session.get(User, driver.user_id)
    assert driver_user is not None
    driver_user.full_name = "Jordan Driver"

    await transition(db_session, order, OrderStatus.ACKNOWLEDGED, prep_time_estimate_minutes=18)
    await transition(db_session, order, OrderStatus.OPEN_FOR_CLAIM)
    await transition(db_session, order, OrderStatus.CLAIMED, driver_id=driver.id)
    ready_time = datetime.now(UTC) + timedelta(minutes=25)
    await transition(db_session, order, OrderStatus.READY_TIME_SET, ready_time=ready_time)

    response = await client.get(f"/me/orders/{order.id}", headers=auth(customer))

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == OrderStatus.READY_TIME_SET.value
    assert body["restaurant_name"] == restaurant.name
    assert body["items"][0]["name"] == "Burger at checkout"
    assert body["items"][0]["line_total"] == "12.50"
    assert body["subtotal"] == "12.50"
    assert body["tip"] == "2.00"
    assert body["delivery_fee"] == "1.25"
    assert body["service_fee"] == "0.50"
    assert body["tax"] == "1.03"
    assert body["total"] == "17.28"
    assert body["prep_time_estimate_minutes"] == 18
    assert datetime.fromisoformat(body["ready_time"]) == ready_time
    assert body["driver_first_name"] == "Jordan"
    assert "cancellation_note" not in body


async def test_customer_cannot_read_another_customers_order(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, restaurant, address = await _customer_context(
        db_session, email="order-owner@example.com"
    )
    other, other_restaurant, other_address = await _customer_context(
        db_session, email="order-not-owner@example.com"
    )
    order = await _create_order(db_session, other, other_restaurant, other_address)

    response = await client.get(f"/me/orders/{order.id}", headers=auth(customer))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_customer_order_history_exposes_every_lifecycle_state(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, restaurant, address = await _customer_context(
        db_session, email="all-states@example.com"
    )
    for order_status in OrderStatus:
        if order_status == OrderStatus.CANCELLED:
            order = await _create_order(db_session, customer, restaurant, address)
            await transition(
                db_session,
                order,
                OrderStatus.CANCELLED,
                cancellation_reason=CancellationReason.TOO_BUSY,
                cancellation_note="Kitchen closed",
            )
        else:
            await _create_order(db_session, customer, restaurant, address, status=order_status)

    response = await client.get("/me/orders", params={"limit": 100}, headers=auth(customer))

    assert response.status_code == 200
    assert {row["status"] for row in response.json()["orders"]} == {
        order_status.value for order_status in OrderStatus
    }


async def test_customer_order_routes_require_authentication(
    client: AsyncClient,
) -> None:
    response = await client.get("/me/orders")
    assert response.status_code == 401


async def test_customer_sees_order_after_restaurant_acknowledges_it(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer, restaurant, address = await _customer_context(
        db_session, email="acknowledged-customer@example.com"
    )
    staff = await create_user(db_session, email="acknowledging-staff@example.com")
    await add_staff(db_session, staff, restaurant, RestaurantStaffRole.STAFF)
    order = await _create_order(db_session, customer, restaurant, address)

    acknowledged = await client.post(
        f"/restaurants/{restaurant.id}/orders/{order.id}/acknowledge",
        headers=auth(staff),
        json={"prep_time_estimate_minutes": 20},
    )
    customer_detail = await client.get(f"/me/orders/{order.id}", headers=auth(customer))

    assert acknowledged.status_code == 200
    assert customer_detail.status_code == 200
    body = customer_detail.json()
    assert body["status"] == OrderStatus.OPEN_FOR_CLAIM.value
    assert body["prep_time_estimate_minutes"] == 20
    assert body["acknowledged_at"] is not None
