"""Quote creation (SPEC.md "Quotes"). Rate and both amounts are fixed here, never recomputed."""

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from fx_engine.accounts import require_customer
from fx_engine.config import Settings
from fx_engine.errors import QuoteNotFound, SameCurrency
from fx_engine.money import Currency, convert, from_minor, parse_amount, parse_currency, to_minor
from fx_engine.rates import fresh_rates


@dataclass(frozen=True)
class Quote:
    id: str
    customer_id: str
    from_currency: Currency
    to_currency: Currency
    source_amount: Decimal
    target_amount: Decimal
    rate: Decimal
    rates_as_of: datetime
    created_at: datetime
    expires_at: datetime
    status: str
    trace_id: str

    def is_expired(self, now: datetime) -> bool:
        return now >= self.expires_at


def create_quote(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    customer_id: str,
    from_currency: str,
    to_currency: str,
    amount: str,
    now: datetime,
    trace_id: str,
) -> Quote:
    frm, to = parse_currency(from_currency), parse_currency(to_currency)
    if frm is to:
        raise SameCurrency("from_currency and to_currency must differ")
    source = parse_amount(amount, frm)
    require_customer(conn, customer_id)
    snapshot = fresh_rates(conn, settings, now)

    rate = snapshot.rate(frm, to, settings.spreads_bps)
    quote = Quote(
        id=str(uuid.uuid4()),
        customer_id=customer_id,
        from_currency=frm,
        to_currency=to,
        source_amount=source,
        target_amount=convert(source, rate, to),
        rate=rate,
        rates_as_of=snapshot.published_at,
        created_at=now,
        expires_at=now + settings.quote_ttl,
        status="OPEN",
        trace_id=trace_id,
    )
    conn.execute(
        """
        INSERT INTO quotes (id, customer_id, from_currency, to_currency, source_minor,
                            target_minor, rate, rates_as_of, created_at, expires_at,
                            status, trace_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            quote.id, customer_id, frm.value, to.value,
            to_minor(quote.source_amount, frm), to_minor(quote.target_amount, to),
            str(rate), quote.rates_as_of.isoformat(), now.isoformat(),
            quote.expires_at.isoformat(), quote.status, trace_id,
        ),
    )
    return quote


def get_quote(conn: sqlite3.Connection, quote_id: str) -> Quote:
    row = conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    if row is None:
        raise QuoteNotFound(f"quote {quote_id} not found")
    frm, to = Currency(row["from_currency"]), Currency(row["to_currency"])
    return Quote(
        id=row["id"],
        customer_id=row["customer_id"],
        from_currency=frm,
        to_currency=to,
        source_amount=from_minor(row["source_minor"], frm),
        target_amount=from_minor(row["target_minor"], to),
        rate=Decimal(row["rate"]),
        rates_as_of=datetime.fromisoformat(row["rates_as_of"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        expires_at=datetime.fromisoformat(row["expires_at"]),
        status=row["status"],
        trace_id=row["trace_id"],
    )
