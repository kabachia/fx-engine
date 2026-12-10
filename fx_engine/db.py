"""SQLite connection, schema and transaction helper.

Concurrency model (SPEC.md): one connection per thread/request, autocommit
mode (`isolation_level=None`) with explicit transactions. Writers that
read-then-write use `transaction(conn, immediate=True)`, which takes the
database write lock up front so concurrent writers queue instead of racing.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

BUSY_TIMEOUT_MS = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id          TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS balances (
    customer_id   TEXT    NOT NULL REFERENCES customers(id),
    currency      TEXT    NOT NULL,
    amount_minor  INTEGER NOT NULL CHECK (amount_minor >= 0),
    PRIMARY KEY (customer_id, currency)
);

CREATE TABLE IF NOT EXISTS rates (
    currency      TEXT PRIMARY KEY,
    mid           TEXT NOT NULL,          -- Decimal as text: units per 1 USD
    fetched_at    TEXT NOT NULL,
    published_at  TEXT NOT NULL,
    source        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quotes (
    id             TEXT PRIMARY KEY,
    customer_id    TEXT    NOT NULL REFERENCES customers(id),
    from_currency  TEXT    NOT NULL,
    to_currency    TEXT    NOT NULL,
    source_minor   INTEGER NOT NULL CHECK (source_minor > 0),
    target_minor   INTEGER NOT NULL CHECK (target_minor > 0),
    rate           TEXT    NOT NULL,
    rates_as_of    TEXT    NOT NULL,
    created_at     TEXT    NOT NULL,
    expires_at     TEXT    NOT NULL,
    status         TEXT    NOT NULL DEFAULT 'OPEN'
                           CHECK (status IN ('OPEN', 'EXECUTED')),
    trace_id       TEXT    NOT NULL,
    CHECK (from_currency <> to_currency)
);

CREATE TABLE IF NOT EXISTS transactions (
    id            TEXT PRIMARY KEY,
    quote_id      TEXT NOT NULL UNIQUE REFERENCES quotes(id),
    customer_id   TEXT NOT NULL REFERENCES customers(id),
    executed_at   TEXT NOT NULL,
    trace_id      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    customer_id  TEXT NOT NULL REFERENCES customers(id),
    key          TEXT NOT NULL,
    quote_id     TEXT NOT NULL REFERENCES quotes(id),
    response     TEXT NOT NULL,           -- JSON body returned on success
    created_at   TEXT NOT NULL,
    PRIMARY KEY (customer_id, key)
);
"""


def connect(path: str) -> sqlite3.Connection:
    # check_same_thread=False: a connection is owned by one request (or one
    # refresh) and used by one thread at a time, but FastAPI may run a
    # dependency's setup, the endpoint and its teardown on different
    # threadpool threads. Connections are never shared concurrently.
    conn = sqlite3.connect(
        path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    # FULL, not NORMAL: in WAL mode NORMAL can lose the last commits on power
    # loss, which for a ledger means a confirmed execute could vanish.
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def transaction(conn: sqlite3.Connection, *, immediate: bool = False) -> Iterator[None]:
    """Run the block in one transaction: COMMIT on success, ROLLBACK on any error."""
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
