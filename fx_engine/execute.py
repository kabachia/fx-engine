"""Quote execution (SPEC.md "Execute"). Stub: tests for I1-I5 are written first."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime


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
    raise NotImplementedError
