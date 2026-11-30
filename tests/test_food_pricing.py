from decimal import Decimal

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.main import app
from app.models import MenuItem, MenuItemModifier, ModifierOption, User
from app.schemas.food import QuoteItemRequest, QuoteRequest
from app.services.pricing import calculate_quote
from tests.factories import auth, create_restaurant, create_user


def _settings(
    *,
    delivery_fee: Decimal = Decimal("0.00"),
    service_fee: Decimal = Decimal("0.00"),
) -> Settings:
    return Settings(
        _env_file=None,
        delivery_fee=delivery_fee,
        service_fee=service_fee,
        sales_tax_rate=Decimal("0.0825"),
    )


def _burger(
    *,
    restaurant_id: int = 1,
    is_available: bool = True,
    is_archived: bool = False,
) -> MenuItem:
    return MenuItem(
        id=10,
        restaurant_id=restaurant_id,
        name="Burger",
        price=Decimal("12.50"),
        is_available=is_available,
        is_archived=is_archived,
        modifiers=[
            MenuItemModifier(
                id=20,
                menu_item_id=10,
                name="Size",
                min_selections=1,
                max_selections=1,
                options=[
                    ModifierOption(
                        id=30, modifier_id=20, name="Regular", price_delta=Decimal("0.00")
                    ),
                    ModifierOption(
                        id=31, modifier_id=20, name="Large", price_delta=Decimal("2.00")
                    ),
                ],
            ),
            MenuItemModifier(
                id=21,
                menu_item_id=10,
                name="Toppings",
                min_selections=0,
                max_selections=1,
                options=[
                    ModifierOption(
                        id=32, modifier_id=21, name="Avocado", price_delta=Decimal("1.50")
                    )
                ],
            ),
        ],
    )


def test_quote_prices_modifiers_quantity_tax_and_tip() -> None:
    item = _burger()
    request = QuoteRequest(
        items=[
            QuoteItemRequest(
                menu_item_id=item.id,
                quantity=2,
                modifier_option_ids=[31, 32],
            )
        ],
        tip=Decimal("3.21"),
    )

    quote = calculate_quote(1, request, {item.id: item}, _settings())

    assert quote.items[0].base_unit_price == Decimal("12.50")
    assert quote.items[0].modifier_total == Decimal("3.50")
    assert quote.items[0].unit_price == Decimal("16.00")
    assert quote.items[0].line_total == Decimal("32.00")
    assert quote.subtotal == Decimal("32.00")
    assert quote.tip == Decimal("3.21")
    assert quote.tax_rate_percent == Decimal("8.25")
    assert quote.tax == Decimal("2.64")
    assert quote.total == Decimal("37.85")


def test_quote_uses_configured_fees_and_rounds_tax_to_cents() -> None:
    item = _burger()
    item.price = Decimal("0.10")
    item.modifiers = []
    request = QuoteRequest(
        items=[QuoteItemRequest(menu_item_id=item.id, quantity=1)],
        tip=Decimal("0.02"),
    )

    quote = calculate_quote(
        1,
        request,
        {item.id: item},
        _settings(delivery_fee=Decimal("2.50"), service_fee=Decimal("1.00")),
    )

    assert quote.subtotal == Decimal("0.10")
    assert quote.delivery_fee == Decimal("2.50")
    assert quote.service_fee == Decimal("1.00")
    assert quote.tax == Decimal("0.01")
    assert quote.total == Decimal("3.63")


def test_quote_rejects_total_outside_order_column_range() -> None:
    item = _burger()
    item.price = Decimal("99999999.99")
    item.modifiers = []
    request = QuoteRequest(
        items=[QuoteItemRequest(menu_item_id=item.id, quantity=2)],
    )

    with pytest.raises(HTTPException, match="outside the supported range") as exc_info:
        calculate_quote(1, request, {item.id: item}, _settings())

    assert exc_info.value.status_code == 422


@pytest.mark.parametrize(
    ("option_ids", "message"),
    [
        ([], "requires at least"),
        ([30, 31], "allows at most"),
        ([999], "not available for menu item"),
    ],
)
def test_quote_rejects_invalid_modifier_selections(option_ids: list[int], message: str) -> None:
    item = _burger()
    request = QuoteRequest(
        items=[QuoteItemRequest(menu_item_id=item.id, quantity=1, modifier_option_ids=option_ids)]
    )

    with pytest.raises(HTTPException, match=message) as exc_info:
        calculate_quote(1, request, {item.id: item}, _settings())

    assert exc_info.value.status_code == 422


def test_quote_rejects_option_from_another_item() -> None:
    item = _burger()
    other_item = MenuItem(
        id=11,
        restaurant_id=1,
        name="Fries",
        price=Decimal("4.00"),
        is_available=True,
        is_archived=False,
        modifiers=[
            MenuItemModifier(
                id=22,
                menu_item_id=11,
                name="Seasoning",
                options=[
                    ModifierOption(id=40, modifier_id=22, name="Spicy", price_delta=Decimal("0.50"))
                ],
            )
        ],
    )
    request = QuoteRequest(
        items=[QuoteItemRequest(menu_item_id=item.id, quantity=1, modifier_option_ids=[40])]
    )

    with pytest.raises(HTTPException, match="not available for menu item") as exc_info:
        calculate_quote(1, request, {item.id: item, other_item.id: other_item}, _settings())

    assert exc_info.value.status_code == 422


@pytest.mark.parametrize(
    ("item", "restaurant_id", "message"),
    [
        (_burger(is_archived=True), 1, "is archived"),
        (_burger(is_available=False), 1, "is unavailable"),
        (_burger(restaurant_id=2), 1, "not on this restaurant"),
    ],
)
def test_quote_rejects_archived_unavailable_and_other_restaurant_items(
    item: MenuItem, restaurant_id: int, message: str
) -> None:
    request = QuoteRequest(items=[QuoteItemRequest(menu_item_id=item.id, quantity=1)])

    with pytest.raises(HTTPException, match=message) as exc_info:
        calculate_quote(restaurant_id, request, {item.id: item}, _settings())

    assert exc_info.value.status_code == 422


async def test_quote_endpoint_loads_menu_and_returns_breakdown(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer: User = await create_user(db_session, email="quote@example.com")
    restaurant = await create_restaurant(db_session, "Quote Kitchen")
    item = MenuItem(
        restaurant_id=restaurant.id,
        name="Burger",
        price=Decimal("12.50"),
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
    db_session.add(item)
    await db_session.flush()
    large = item.modifiers[0].options[1]
    app.dependency_overrides[get_settings] = lambda: _settings()

    response = await client.post(
        f"/food/restaurants/{restaurant.id}/quote",
        headers=auth(customer),
        json={
            "items": [
                {
                    "menu_item_id": item.id,
                    "quantity": 2,
                    "modifier_option_ids": [large.id],
                }
            ],
            "tip": "3.21",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "menu_item_id": item.id,
                "name": "Burger",
                "quantity": 2,
                "base_unit_price": "12.50",
                "modifiers": [
                    {
                        "id": item.modifiers[0].id,
                        "name": "Size",
                        "options": [
                            {
                                "id": large.id,
                                "name": "Large",
                                "price_delta": "2.00",
                            }
                        ],
                    }
                ],
                "modifier_total": "2.00",
                "unit_price": "14.50",
                "line_total": "29.00",
            }
        ],
        "subtotal": "29.00",
        "tip": "3.21",
        "delivery_fee": "0.00",
        "service_fee": "0.00",
        "tax_rate_percent": "8.25",
        "tax": "2.39",
        "total": "34.60",
    }


async def test_quote_requires_login(client: AsyncClient, db_session: AsyncSession) -> None:
    restaurant = await create_restaurant(db_session)

    response = await client.post(
        f"/food/restaurants/{restaurant.id}/quote",
        json={"items": [{"menu_item_id": 1, "quantity": 1}]},
    )

    assert response.status_code == 401
