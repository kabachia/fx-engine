"""Rate fetching, validation, storage and freshness (SPEC.md "Rate-source failure policy")."""

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

import httpx

from fx_engine.config import Settings
from fx_engine.db import transaction
from fx_engine.errors import RateSourceError, RatesStale
from fx_engine.money import Currency, all_in_rate

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateSnapshot:
    mids: dict[Currency, Decimal]  # units of currency per 1 USD; USD == 1
    published_at: datetime
    fetched_at: datetime
    source: str

    def rate(self, frm: Currency, to: Currency, spreads_bps: dict[Currency, Decimal]) -> Decimal:
        return all_in_rate(self.mids[frm], self.mids[to], spreads_bps[frm], spreads_bps[to])


class RateProvider(Protocol):
    name: str

    def fetch(self) -> tuple[dict[Currency, Decimal], datetime]:
        """Return (mids per USD, provider publish time) or raise RateSourceError."""
        ...


class OpenErApiProvider:
    """open.er-api.com: free, keyless, USD base, publishes once a day."""

    name = "open.er-api.com"

    def __init__(
        self,
        url: str,
        timeout_s: float,
        retries: int,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._url = url
        self._timeout = timeout_s
        self._retries = retries
        self._sleep = sleep

    def fetch(self) -> tuple[dict[Currency, Decimal], datetime]:
        last_error: Exception | None = None
        for attempt in range(self._retries + 1):
            if attempt:
                self._sleep(0.2 * 2 ** (attempt - 1))
            try:
                response = httpx.get(self._url, timeout=self._timeout)
                response.raise_for_status()
                # parse_float=Decimal: rates must never pass through float.
                return self._parse(response.json(parse_float=Decimal))
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_error = exc
                log.warning("rate fetch attempt failed",
                            extra={"attempt": attempt + 1, "error": repr(exc)})
        raise RateSourceError(f"rate source unreachable: {last_error!r}")

    @staticmethod
    def _parse(body: object) -> tuple[dict[Currency, Decimal], datetime]:
        if not isinstance(body, dict) or body.get("result") != "success":
            raise RateSourceError("rate source returned an error payload")
        if body.get("base_code") != "USD":
            raise RateSourceError(f"unexpected base currency {body.get('base_code')!r}")
        raw = body.get("rates") or {}
        mids: dict[Currency, Decimal] = {}
        for currency in Currency:
            value = raw.get(currency.value)
            valid_type = isinstance(value, (Decimal, int)) and not isinstance(value, bool)
            mid = Decimal(value) if valid_type else None
            if mid is None or not mid.is_finite() or mid <= 0:
                raise RateSourceError(f"missing or invalid rate for {currency}: {value!r}")
            mids[currency] = mid
        if mids[Currency.USD] != 1:
            raise RateSourceError("USD rate against a USD base must be 1")
        try:
            published = datetime.fromtimestamp(int(body["time_last_update_unix"]), UTC)
        except (KeyError, TypeError, ValueError):
            raise RateSourceError("missing publish timestamp") from None
        return mids, published


def load_rates(conn: sqlite3.Connection) -> RateSnapshot | None:
    rows = conn.execute("SELECT currency, mid, fetched_at, published_at, source FROM rates").fetchall()
    if len(rows) != len(Currency):
        return None
    first = rows[0]
    return RateSnapshot(
        mids={Currency(r["currency"]): Decimal(r["mid"]) for r in rows},
        published_at=datetime.fromisoformat(first["published_at"]),
        fetched_at=datetime.fromisoformat(first["fetched_at"]),
        source=first["source"],
    )


def refresh_rates(
    conn: sqlite3.Connection,
    provider: RateProvider,
    settings: Settings,
    now: datetime,
    *,
    force: bool = False,
) -> RateSnapshot:
    """Fetch, sanity-check against stored rates, store. On any failure the old rates stay.

    `force` is the operator override: it skips only the move check.
    """
    mids, published = provider.fetch()  # network call stays outside the lock
    snapshot = RateSnapshot(mids=mids, published_at=published, fetched_at=now, source=provider.name)
    with transaction(conn, immediate=True):
        previous = load_rates(conn)
        if previous is not None and force:
            log.warning("rate move check overridden by operator",
                        extra={"old": {c.value: str(m) for c, m in previous.mids.items()},
                               "new": {c.value: str(m) for c, m in mids.items()}})
        elif previous is not None:
            _check_moves(previous.mids, mids, settings.max_rate_move)
        conn.executemany(
            """
            INSERT INTO rates (currency, mid, fetched_at, published_at, source)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (currency) DO UPDATE SET
                mid = excluded.mid, fetched_at = excluded.fetched_at,
                published_at = excluded.published_at, source = excluded.source
            """,
            [
                (c.value, str(m), now.isoformat(), published.isoformat(), provider.name)
                for c, m in mids.items()
            ],
        )
    return snapshot


def _check_moves(old: dict[Currency, Decimal], new: dict[Currency, Decimal], limit: Decimal) -> None:
    for currency, mid in new.items():
        move = abs(mid - old[currency]) / old[currency]
        if move > limit:
            raise RateSourceError(
                f"{currency} moved {move:.2%} (limit {limit:.0%}); rejected pending manual review"
            )


def staleness_reason(snapshot: RateSnapshot | None, settings: Settings, now: datetime) -> str | None:
    """None if rates may be quoted on, else why not. Shared by quoting and /healthz."""
    if snapshot is None:
        return "no rates loaded"
    if now - snapshot.fetched_at > settings.max_fetch_age:
        return f"last successful fetch at {snapshot.fetched_at.isoformat()}"
    if now - snapshot.published_at > settings.max_published_age:
        return f"provider rates published at {snapshot.published_at.isoformat()}"
    return None


def fresh_rates(conn: sqlite3.Connection, settings: Settings, now: datetime) -> RateSnapshot:
    snapshot = load_rates(conn)
    reason = staleness_reason(snapshot, settings, now)
    if snapshot is None or reason is not None:
        raise RatesStale(f"rates are stale: {reason}")
    return snapshot
