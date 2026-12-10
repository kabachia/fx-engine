"""Customers and balances. Balances are integer minor units in the DB."""

import sqlite3
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from fx_engine.db import transaction
from fx_engine.errors import CustomerNotFound, InsufficientFunds
from fx_engine.money import Currency, from_minor, to_minor


def create_customer(conn: sqlite3.Connection) -> str:
    customer_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO customers (id, created_at) VALUES (?, ?)",
        (customer_id, datetime.now(UTC).isoformat()),
    )
    return customer_id


def require_customer(conn: sqlite3.Connection, customer_id: str) -> None:
    row = conn.execute("SELECT 1 FROM customers WHERE id = ?", (customer_id,)).fetchone()
    if row is None:
        raise CustomerNotFound(f"customer {customer_id} not found")


def credit(conn: sqlite3.Connection, customer_id: str, currency: Currency, amount: Decimal) -> None:
    """Add `amount` to a balance. Callers inside a transaction pass their conn."""
    conn.execute(
        """
        INSERT INTO balances (customer_id, currency, amount_minor) VALUES (?, ?, ?)
        ON CONFLICT (customer_id, currency)
        DO UPDATE SET amount_minor = amount_minor + excluded.amount_minor
        """,
        (customer_id, currency.value, to_minor(amount, currency)),
    )


def debit(conn: sqlite3.Connection, customer_id: str, currency: Currency, amount: Decimal) -> None:
    """Subtract `amount` only if covered: one conditional UPDATE, no read-then-write."""
    minor = to_minor(amount, currency)
    cursor = conn.execute(
        """
        UPDATE balances SET amount_minor = amount_minor - ?
        WHERE customer_id = ? AND currency = ? AND amount_minor >= ?
        """,
        (minor, customer_id, currency.value, minor),
    )
    if cursor.rowcount != 1:
        raise InsufficientFunds(f"insufficient {currency} balance for {amount}")


def credit_customer(
    conn: sqlite3.Connection, customer_id: str, currency: Currency, amount: Decimal
) -> None:
    """Test-fixture credit: checks the customer exists, in its own transaction."""
    with transaction(conn, immediate=True):
        require_customer(conn, customer_id)
        credit(conn, customer_id, currency, amount)


def get_balances(conn: sqlite3.Connection, customer_id: str) -> dict[Currency, Decimal]:
    """All four currencies, zero where the customer has no balance row."""
    require_customer(conn, customer_id)
    rows = conn.execute(
        "SELECT currency, amount_minor FROM balances WHERE customer_id = ?", (customer_id,)
    ).fetchall()
    held = {Currency(r["currency"]): r["amount_minor"] for r in rows}
    return {c: from_minor(held.get(c, 0), c) for c in Currency}
