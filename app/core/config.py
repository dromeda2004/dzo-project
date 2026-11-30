from decimal import Decimal
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Central app configuration, loaded from environment variables / .env.
    See .env.example for the full list of expected variables.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "local"
    debug: bool = True

    database_url: str = "postgresql+asyncpg://dzo:dzo@localhost:5432/dzo"
    alembic_database_url: str = "postgresql+psycopg2://dzo:dzo@localhost:5432/dzo"

    # MUST be overridden via .env in any shared environment — this default is
    # intentionally obvious so it's never mistaken for a real secret.
    secret_key: str = "dev-insecure-secret-change-in-production"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24
    # Login with stay_signed_in, for a restaurant's shared kitchen tablet so it isn't
    # logged out mid-service (epic3.task7). Removing the account from the
    # restaurant's staff still cuts access on its next request.
    stay_signed_in_expire_days: int = 30

    # Pilot checkout pricing. Tax is a fractional rate (0.0825 = 8.25%) and
    # applies to the food subtotal; voluntary tips and fees are excluded.
    delivery_fee: Decimal = Field(default=Decimal("0.00"), ge=0, max_digits=10, decimal_places=2)
    service_fee: Decimal = Field(default=Decimal("0.00"), ge=0, max_digits=10, decimal_places=2)
    sales_tax_rate: Decimal = Field(
        default=Decimal("0.0825"), ge=0, le=1, max_digits=5, decimal_places=4
    )

    # Third-party integration credentials — provider not yet confirmed for any
    # of these (see DZO_TECH_ROADMAP.md §5). Unused stubs until roadmap Epic 5
    # (payments) / Epic 6 (DZO Ride) wire up a real integration; optional so
    # their absence never breaks local dev or tests.
    stripe_secret_key: str | None = None
    google_maps_api_key: str | None = None
    fcm_server_key: str | None = None

    # OpenTelemetry tracing (see app/core/telemetry.py). Base URL of an OTLP/HTTP
    # collector, e.g. http://localhost:4318 for the local Jaeger in
    # docker-compose.yml; unset means spans are created but never exported.
    otel_service_name: str = "dzo-backend"
    otel_exporter_otlp_endpoint: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
