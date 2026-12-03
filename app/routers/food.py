"""Restaurant discovery and menus for customers (epic4.task4).

Any logged-in user can browse. Only active restaurants are visible; an inactive one is
404, the same as one that doesn't exist. Archived menu items never appear. Items the
restaurant has 86'd appear with `is_available: false`, so the menu doesn't reshuffle
every time something sells out.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.models import Restaurant, User
from app.schemas.food import (
    CategoryOut,
    CheckoutRequest,
    CheckoutResponse,
    MenuItemOut,
    MenuOut,
    QuoteRequest,
    QuoteResponse,
    RestaurantDetailOut,
    RestaurantSummaryOut,
)
from app.services.availability import load_windows
from app.services.checkout import place_order
from app.services.menu import load_menu
from app.services.payment_processor import PaymentProcessor, get_payment_processor
from app.services.pricing import quote_menu

router = APIRouter(
    prefix="/food/restaurants", tags=["food"], dependencies=[Depends(get_current_user)]
)


@router.get("", response_model=list[RestaurantSummaryOut])
async def list_restaurants(db: AsyncSession = Depends(get_db)) -> list[RestaurantSummaryOut]:
    """Active restaurants, those taking orders right now first, then by name."""
    restaurants = list(
        await db.scalars(
            select(Restaurant)
            .where(Restaurant.is_active.is_(True))
            .order_by(Restaurant.name, Restaurant.id)
        )
    )
    windows = await load_windows(db, (r.id for r in restaurants))
    now = datetime.now(UTC)
    summaries = [RestaurantSummaryOut.build(r, windows[r.id], now) for r in restaurants]
    # Stable sort: within each group, the name order from the query is kept.
    return sorted(summaries, key=lambda s: not s.accepting_orders)


@router.get("/{restaurant_id}/menu", response_model=MenuOut)
async def get_menu(restaurant_id: int, db: AsyncSession = Depends(get_db)) -> MenuOut:
    """The restaurant (with its hours and whether it's taking orders) and its menu.
    Categories with no items are left out."""
    restaurant = await db.scalar(
        select(Restaurant).where(Restaurant.id == restaurant_id, Restaurant.is_active.is_(True))
    )
    if restaurant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Restaurant not found")

    windows = (await load_windows(db, [restaurant.id]))[restaurant.id]
    categories, by_category = await load_menu(db, restaurant.id)
    return MenuOut(
        restaurant=RestaurantDetailOut.build(restaurant, windows, datetime.now(UTC)),
        categories=[
            CategoryOut(id=c.id, name=c.name, items=[MenuItemOut.of(i) for i in by_category[c.id]])
            for c in categories
            if by_category[c.id]
        ],
        uncategorized_items=[MenuItemOut.of(i) for i in by_category[None]],
    )


@router.post("/{restaurant_id}/quote", response_model=QuoteResponse)
async def quote(
    restaurant_id: int,
    payload: QuoteRequest,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> QuoteResponse:
    """Validate a cart against current menu data and return its server-priced total."""
    restaurant = await db.scalar(
        select(Restaurant.id).where(Restaurant.id == restaurant_id, Restaurant.is_active.is_(True))
    )
    if restaurant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Restaurant not found")
    return await quote_menu(db, restaurant_id, payload, settings)


@router.post(
    "/{restaurant_id}/orders",
    response_model=CheckoutResponse,
    status_code=status.HTTP_201_CREATED,
)
async def checkout(
    restaurant_id: int,
    payload: CheckoutRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    payment_processor: PaymentProcessor = Depends(get_payment_processor),
) -> CheckoutResponse:
    """Re-price, authorize and place a delivery order exactly once per client key."""
    return await place_order(
        db,
        customer_id=user.id,
        restaurant_id=restaurant_id,
        idempotency_key=idempotency_key,
        payload=payload,
        settings=settings,
        payment_processor=payment_processor,
    )
