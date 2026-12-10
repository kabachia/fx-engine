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
        """Deploy-specific values, plus timing overrides used by the demo scripts."""
        env = os.environ
        defaults = cls()

        def seconds(name: str, default: timedelta) -> timedelta:
            return timedelta(seconds=float(env[name])) if name in env else default

        return cls(
            db_path=env.get("FX_DB_PATH", defaults.db_path),
            rates_url=env.get("FX_RATES_URL", defaults.rates_url),
            fetch_timeout_s=float(env.get("FX_FETCH_TIMEOUT_S", defaults.fetch_timeout_s)),
            refresh_interval=seconds("FX_REFRESH_INTERVAL_S", defaults.refresh_interval),
            max_fetch_age=seconds("FX_MAX_FETCH_AGE_S", defaults.max_fetch_age),
        )
