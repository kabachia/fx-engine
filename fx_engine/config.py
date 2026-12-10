"""Runtime configuration. Values are the SPEC.md defaults; env overrides the deploy-specific ones."""

import os
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from fx_engine.money import Currency


def _default_spreads() -> dict[Currency, Decimal]:
    # Half-spread vs USD in basis points (SPEC.md "Rates, spreads & routing").
    return {
        Currency.USD: Decimal(0),
        Currency.EUR: Decimal(25),
        Currency.KES: Decimal(150),
        Currency.NGN: Decimal(150),
    }


@dataclass(frozen=True)
class Settings:
    db_path: str = "fx.db"
    rates_url: str = "https://open.er-api.com/v6/latest/USD"
    spreads_bps: dict[Currency, Decimal] = field(default_factory=_default_spreads)
    quote_ttl: timedelta = timedelta(seconds=60)
    fetch_timeout_s: float = 3.0
    fetch_retries: int = 2
    refresh_interval: timedelta = timedelta(minutes=10)
    max_fetch_age: timedelta = timedelta(hours=1)
    max_published_age: timedelta = timedelta(hours=26)
    max_rate_move: Decimal = Decimal("0.10")

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.environ.get("FX_DB_PATH", cls.db_path),
            rates_url=os.environ.get("FX_RATES_URL", cls.rates_url),
        )
