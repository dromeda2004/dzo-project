"""Server-side menu pricing for customer quotes (epic4.task5)."""

from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import MenuItem
from app.schemas.food import (
    QuotedModifierOut,
    QuotedOptionOut,
    QuoteLineOut,
    QuoteRequest,
    QuoteResponse,
)
from app.services.menu import ITEM_TREE

CENTS = Decimal("0.01")
MAX_MONEY = Decimal("99999999.99")


def _money(amount: Decimal) -> Decimal:
    rounded = amount.quantize(CENTS, rounding=ROUND_HALF_UP)
    if rounded < 0 or rounded > MAX_MONEY:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Calculated price is outside the supported range",
        )
    return rounded


def calculate_quote(
    restaurant_id: int,
    payload: QuoteRequest,
    menu_items: dict[int, MenuItem],
    settings: Settings,
) -> QuoteResponse:
    """Validate selections and calculate a quote from the current menu prices."""
    lines: list[QuoteLineOut] = []
    subtotal = Decimal("0.00")

    for requested in payload.items:
        item = menu_items.get(requested.menu_item_id)
        if item is None or item.restaurant_id != restaurant_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Menu item {requested.menu_item_id} is not on this restaurant's menu",
            )
        if item.is_archived:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Menu item {requested.menu_item_id} is archived",
            )
        if not item.is_available:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Menu item {requested.menu_item_id} is unavailable",
            )

        selected_ids = set(requested.modifier_option_ids)
        option_to_modifier = {
            option.id: modifier.id for modifier in item.modifiers for option in modifier.options
        }
        for option_id in selected_ids:
            modifier_id = option_to_modifier.get(option_id)
            if modifier_id is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Modifier option {option_id} is not available for menu item {item.id}",
                )

        selected_modifiers: list[QuotedModifierOut] = []
        modifier_total = Decimal("0.00")
        for modifier in item.modifiers:
            selected_options = [option for option in modifier.options if option.id in selected_ids]
            selected_count = len(selected_options)
            if selected_count < modifier.min_selections:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Modifier '{modifier.name}' requires at least "
                    f"{modifier.min_selections} selection(s)",
                )
            if modifier.max_selections is not None and selected_count > modifier.max_selections:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Modifier '{modifier.name}' allows at most "
                    f"{modifier.max_selections} selection(s)",
                )
            if selected_options:
                modifier_total += sum(
                    (option.price_delta for option in selected_options), Decimal("0.00")
                )
                selected_modifiers.append(
                    QuotedModifierOut(
                        id=modifier.id,
                        name=modifier.name,
                        options=[
                            QuotedOptionOut(
                                id=option.id,
                                name=option.name,
                                price_delta=_money(option.price_delta),
                            )
                            for option in selected_options
                        ],
                    )
                )

        base_unit_price = _money(item.price)
        modifier_total = _money(modifier_total)
        unit_price = _money(base_unit_price + modifier_total)
        line_total = _money(unit_price * requested.quantity)
        subtotal += line_total
        lines.append(
            QuoteLineOut(
                menu_item_id=item.id,
                name=item.name,
                quantity=requested.quantity,
                base_unit_price=base_unit_price,
                modifiers=selected_modifiers,
                modifier_total=modifier_total,
                unit_price=unit_price,
                line_total=line_total,
            )
        )

    subtotal = _money(subtotal)
    tip = _money(payload.tip)
    delivery_fee = _money(settings.delivery_fee)
    service_fee = _money(settings.service_fee)
    # Pilot tax applies to food and selected modifiers only; tips and fees are excluded.
    tax = _money(subtotal * settings.sales_tax_rate)
    total = _money(subtotal + tip + delivery_fee + service_fee + tax)

    return QuoteResponse(
        items=lines,
        subtotal=subtotal,
        tip=tip,
        delivery_fee=delivery_fee,
        service_fee=service_fee,
        tax_rate_percent=_money(settings.sales_tax_rate * Decimal("100")),
        tax=tax,
        total=total,
    )


async def quote_menu(
    db: AsyncSession,
    restaurant_id: int,
    payload: QuoteRequest,
    settings: Settings,
) -> QuoteResponse:
    item_ids = {line.menu_item_id for line in payload.items}
    menu_items = list(
        await db.scalars(
            select(MenuItem)
            .options(ITEM_TREE)
            .where(MenuItem.id.in_(item_ids))
            .execution_options(populate_existing=True)
        )
    )
    return calculate_quote(
        restaurant_id,
        payload,
        {item.id: item for item in menu_items},
        settings,
    )
