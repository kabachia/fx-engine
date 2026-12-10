"""Quote execution (SPEC.md "Execute"): one BEGIN IMMEDIATE transaction, both legs or neither."""

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime

from fx_engine.accounts import credit, debit
from fx_engine.db import transaction
from fx_engine.errors import (
    IdempotencyKeyReused,
    MissingIdempotencyKey,
    QuoteAlreadyExecuted,
    QuoteExpired,
    QuoteNotFound,
)
from fx_engine.money import format_amount
from fx_engine.quotes import get_quote

log = logging.getLogger(__name__)

MAX_KEY_LENGTH = 255


@dataclass(frozen=True)
class ExecuteResult:
    body: dict
    replayed: bool


def execute_quote(
    conn: sqlite3.Connection,
    *,
    quote_id: str,
    customer_id: str,
    idempotency_key: str,
    now: datetime,
    trace_id: str,
) -> ExecuteResult:
    if not idempotency_key.strip() or len(idempotency_key) > MAX_KEY_LENGTH:
        raise MissingIdempotencyKey(
            f"Idempotency-Key header is required (1-{MAX_KEY_LENGTH} characters)"
        )

    # The write lock is taken before anything is read, so every check below
    # sees a state no concurrent execute can change until we commit.
    with transaction(conn, immediate=True):
        stored = conn.execute(
            "SELECT quote_id, response FROM idempotency_keys WHERE customer_id = ? AND key = ?",
            (customer_id, idempotency_key),
        ).fetchone()
        if stored is not None:
            if stored["quote_id"] != quote_id:
                raise IdempotencyKeyReused("Idempotency-Key was already used for another quote")
            log.info("execute replayed", extra={"trace_id": trace_id, "quote_id": quote_id})
            return ExecuteResult(json.loads(stored["response"]), replayed=True)

        quote = get_quote(conn, quote_id)
        if quote.customer_id != customer_id:
            # 404, not 403: don't confirm that another customer's quote exists.
            raise QuoteNotFound(f"quote {quote_id} not found")
        if quote.status == "EXECUTED":
            raise QuoteAlreadyExecuted(f"quote {quote_id} was already executed")
        if quote.is_expired(now):
            raise QuoteExpired(f"quote {quote_id} expired at {quote.expires_at.isoformat()}")

        debit(conn, customer_id, quote.from_currency, quote.source_amount)
        credit(conn, customer_id, quote.to_currency, quote.target_amount)

        marked = conn.execute(
            "UPDATE quotes SET status = 'EXECUTED' WHERE id = ? AND status = 'OPEN'", (quote_id,)
        )
        if marked.rowcount != 1:  # unreachable under the lock; kept as a last line of defence
            raise QuoteAlreadyExecuted(f"quote {quote_id} was already executed")

        transaction_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO transactions (id, quote_id, customer_id, executed_at, trace_id)"
            " VALUES (?, ?, ?, ?, ?)",
            (transaction_id, quote_id, customer_id, now.isoformat(), trace_id),
        )
        body = {
            "transaction_id": transaction_id,
            "quote_id": quote_id,
            "customer_id": customer_id,
            "debited": {
                "currency": quote.from_currency.value,
                "amount": format_amount(quote.source_amount, quote.from_currency),
            },
            "credited": {
                "currency": quote.to_currency.value,
                "amount": format_amount(quote.target_amount, quote.to_currency),
            },
            "rate": str(quote.rate),
            "executed_at": now.isoformat(),
        }
        conn.execute(
            "INSERT INTO idempotency_keys (customer_id, key, quote_id, response, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (customer_id, idempotency_key, quote_id, json.dumps(body), now.isoformat()),
        )

    log.info(
        "quote executed",
        extra={"trace_id": trace_id, "quote_trace_id": quote.trace_id, "quote_id": quote_id,
               "transaction_id": transaction_id},
    )
    return ExecuteResult(body, replayed=False)
