"""Payment authorization boundary used by customer checkout (epic4.task6)."""

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Protocol

from fastapi import Depends, HTTPException, status

from app.core.config import Settings, get_settings


@dataclass(frozen=True)
class PaymentAuthorization:
    payment_intent_id: str


class PaymentDeclinedError(Exception):
    """The processor declined authorization."""


class PaymentVoidError(Exception):
    """The processor could not void an authorization."""


class PaymentProcessor(Protocol):
    async def authorize(self, amount: Decimal, *, idempotency_key: str) -> PaymentAuthorization: ...

    async def void(self, payment_intent_id: str, *, idempotency_key: str) -> None: ...


class FakePaymentProcessor:
    """Deterministic, side-effect-free payment processor for development, CI, and tests."""

    async def authorize(self, amount: Decimal, *, idempotency_key: str) -> PaymentAuthorization:
        digest = sha256(idempotency_key.encode()).hexdigest()
        return PaymentAuthorization(payment_intent_id=f"fake_{digest}")

    async def void(self, payment_intent_id: str, *, idempotency_key: str) -> None:
        return None


def get_payment_processor(
    settings: Settings = Depends(get_settings),
) -> PaymentProcessor:
    if settings.app_env.lower() not in {"local", "dev", "development", "test", "ci"}:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment actions are unavailable until a real payment processor is configured",
        )
    return FakePaymentProcessor()
