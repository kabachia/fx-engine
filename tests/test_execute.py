"""Execute: invariants I1-I5 from SPEC.md, plus the error semantics around them."""

import subprocess
import sys
import textwrap
import threading
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from fx_engine import execute as execute_module
from fx_engine.accounts import create_customer, credit_customer, get_balances
from fx_engine.db import connect
from fx_engine.errors import (
    IdempotencyKeyReused,
    InsufficientFunds,
    MissingIdempotencyKey,
    QuoteAlreadyExecuted,
    QuoteExpired,
    QuoteNotFound,
)
from fx_engine.execute import execute_quote
from fx_engine.money import Currency
from fx_engine.quotes import create_quote, get_quote
from tests.conftest import NOW

# Tests-first: committed red against a stub; removed with the implementation.
pytestmark = pytest.mark.xfail(strict=True, reason="execute not implemented yet")

REPO_ROOT = Path(__file__).resolve().parent.parent
LATER = NOW + timedelta(seconds=5)


@pytest.fixture
def funded(conn):
    customer = create_customer(conn)
    credit_customer(conn, customer, Currency.USD, Decimal("1000.00"))
    return customer


def new_quote(conn, settings, customer, amount="100", frm="USD", to="KES"):
    return create_quote(conn, settings, customer_id=customer, from_currency=frm,
                        to_currency=to, amount=amount, now=NOW, trace_id="quote-trace")


def run(conn, quote, key="key-1", customer=None, now=LATER):
    return execute_quote(conn, quote_id=quote.id, customer_id=customer or quote.customer_id,
                         idempotency_key=key, now=now, trace_id="exec-trace")


def snapshot(conn, customer):
    """Everything execute may touch, for before/after comparisons."""
    return (
        get_balances(conn, customer),
        conn.execute("SELECT id, status FROM quotes ORDER BY id").fetchall(),
        conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0],
    )


def run_in_threads(n, target):
    barrier, results = threading.Barrier(n), [None] * n

    def worker(i):
        barrier.wait()  # release all threads at once to maximise contention
        try:
            results[i] = target(i)
        except Exception as exc:
            results[i] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


# --- happy path & I5 -------------------------------------------------------

def test_i5_execute_moves_exactly_the_quoted_amounts(conn, settings, rates, funded):
    q = new_quote(conn, settings, funded, "100")
    result = run(conn, q)

    balances = get_balances(conn, funded)
    assert balances[Currency.USD] == Decimal("900.00")
    assert balances[Currency.KES] == q.target_amount == Decimal("12721.27")
    assert not result.replayed
    assert result.body["quote_id"] == q.id
    assert result.body["debited"] == {"currency": "USD", "amount": "100.00"}
    assert result.body["credited"] == {"currency": "KES", "amount": "12721.27"}
    assert get_quote(conn, q.id).status == "EXECUTED"


# --- I1: a quote executes at most once --------------------------------------

def test_i1_parallel_execute_succeeds_exactly_once(db_path, conn, settings, rates, funded):
    q = new_quote(conn, settings, funded, "100")
    n = 20

    def attempt(i):
        c = connect(db_path)
        try:
            return run(c, q, key=f"key-{i}")  # distinct keys: idempotency can't help
        finally:
            c.close()

    results = run_in_threads(n, attempt)
    successes = [r for r in results if isinstance(r, execute_module.ExecuteResult)]
    rejected = [r for r in results if isinstance(r, QuoteAlreadyExecuted)]
    assert len(successes) == 1, results
    assert len(rejected) == n - 1, results
    assert get_balances(conn, funded)[Currency.USD] == Decimal("900.00")
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


def test_i1_sequential_second_execute_is_rejected(conn, settings, rates, funded):
    q = new_quote(conn, settings, funded)
    run(conn, q, key="a")
    with pytest.raises(QuoteAlreadyExecuted):
        run(conn, q, key="b")


# --- I2: an idempotency key never moves money twice -------------------------

def test_i2_retry_with_same_key_replays_stored_response(conn, settings, rates, funded):
    q = new_quote(conn, settings, funded)
    first = run(conn, q, key="retry-me")
    second = run(conn, q, key="retry-me", now=NOW + timedelta(minutes=5))  # after expiry too
    assert second.replayed and not first.replayed
    assert second.body == first.body
    assert get_balances(conn, funded)[Currency.USD] == Decimal("900.00")


def test_i2_parallel_retries_with_same_key_move_money_once(db_path, conn, settings, rates, funded):
    q = new_quote(conn, settings, funded)
    n = 20

    def attempt(_):
        c = connect(db_path)
        try:
            return run(c, q, key="same-key")
        finally:
            c.close()

    results = run_in_threads(n, attempt)
    assert all(isinstance(r, execute_module.ExecuteResult) for r in results), results
    assert sum(not r.replayed for r in results) == 1
    assert len({r.body["transaction_id"] for r in results}) == 1
    assert get_balances(conn, funded)[Currency.USD] == Decimal("900.00")


def test_i2_same_key_different_quote_is_rejected(conn, settings, rates, funded):
    q1, q2 = new_quote(conn, settings, funded), new_quote(conn, settings, funded)
    run(conn, q1, key="k")
    before = snapshot(conn, funded)
    with pytest.raises(IdempotencyKeyReused):
        run(conn, q2, key="k")
    assert snapshot(conn, funded) == before


def test_i2_keys_are_scoped_per_customer(conn, settings, rates, funded):
    other = create_customer(conn)
    credit_customer(conn, other, Currency.USD, Decimal("1000.00"))
    run(conn, new_quote(conn, settings, funded), key="shared")
    result = run(conn, new_quote(conn, settings, other), key="shared")
    assert not result.replayed


@pytest.mark.parametrize("key", ["", "   ", "x" * 256])
def test_idempotency_key_required_and_bounded(conn, settings, rates, funded, key):
    with pytest.raises(MissingIdempotencyKey):
        run(conn, new_quote(conn, settings, funded), key=key)


# --- I3: no balance goes negative -------------------------------------------

def test_i3_insufficient_funds_changes_nothing(conn, settings, rates, funded):
    q = new_quote(conn, settings, funded, "1000.01")
    before = snapshot(conn, funded)
    with pytest.raises(InsufficientFunds):
        run(conn, q)
    assert snapshot(conn, funded) == before
    assert get_quote(conn, q.id).status == "OPEN"


def test_i3_failed_execute_does_not_burn_the_key(conn, settings, rates, funded):
    q = new_quote(conn, settings, funded, "1000.01")
    with pytest.raises(InsufficientFunds):
        run(conn, q, key="k")
    credit_customer(conn, funded, Currency.USD, Decimal("0.01"))
    assert not run(conn, q, key="k").replayed  # retry after top-up succeeds
    assert get_balances(conn, funded)[Currency.USD] == Decimal("0.00")


def test_i3_parallel_quotes_cannot_overdraw(db_path, conn, settings, rates, funded):
    """10 quotes of 300 USD against 1000 USD: at most 3 may execute."""
    quotes = [new_quote(conn, settings, funded, "300") for _ in range(10)]

    def attempt(i):
        c = connect(db_path)
        try:
            return run(c, quotes[i], key=f"k{i}")
        finally:
            c.close()

    results = run_in_threads(10, attempt)
    successes = [r for r in results if isinstance(r, execute_module.ExecuteResult)]
    assert len(successes) == 3
    assert all(isinstance(r, InsufficientFunds) for r in results if r not in successes)
    assert get_balances(conn, funded)[Currency.USD] == Decimal("100.00")


# --- I4: both legs or neither -----------------------------------------------

def test_i4_failure_between_legs_rolls_back_both(conn, settings, rates, funded, monkeypatch):
    q = new_quote(conn, settings, funded)
    before = snapshot(conn, funded)

    def exploding_credit(*args, **kwargs):
        raise RuntimeError("injected failure after debit, before credit")

    monkeypatch.setattr(execute_module, "credit", exploding_credit)
    with pytest.raises(RuntimeError, match="injected"):
        run(conn, q)
    assert snapshot(conn, funded) == before
    assert not conn.in_transaction

    monkeypatch.undo()
    assert not run(conn, q).replayed  # quote and key are still usable


def test_i4_process_killed_mid_execute_leaves_no_partial_state(db_path, conn, settings, rates, funded):
    """A real crash: the child debits, then dies with os._exit before crediting."""
    q = new_quote(conn, settings, funded)
    before = snapshot(conn, funded)
    child = textwrap.dedent(f"""
        import os
        from datetime import datetime
        from fx_engine import execute
        from fx_engine.db import connect

        def die(*args, **kwargs):
            os._exit(97)  # no cleanup, no rollback, no finally blocks

        execute.credit = die
        execute.execute_quote(
            connect({db_path!r}), quote_id={q.id!r}, customer_id={funded!r},
            idempotency_key="crash", now=datetime.fromisoformat({LATER.isoformat()!r}),
            trace_id="crash-trace",
        )
    """)
    proc = subprocess.run([sys.executable, "-c", child], cwd=REPO_ROOT, timeout=30)
    assert proc.returncode == 97, "child must die inside the credit leg, not elsewhere"

    fresh = connect(db_path)  # new connection: sees only what was committed
    try:
        assert snapshot(fresh, funded) == before
        assert not run(fresh, q, key="crash").replayed
    finally:
        fresh.close()


# --- other execute errors ---------------------------------------------------

def test_expired_quote(conn, settings, rates, funded):
    q = new_quote(conn, settings, funded)
    before = snapshot(conn, funded)
    with pytest.raises(QuoteExpired):
        run(conn, q, now=q.expires_at)
    assert snapshot(conn, funded) == before


def test_quote_of_another_customer_is_not_found(conn, settings, rates, funded):
    q = new_quote(conn, settings, funded)
    stranger = create_customer(conn)
    with pytest.raises(QuoteNotFound):
        run(conn, q, customer=stranger)


def test_unknown_quote(conn, funded):
    with pytest.raises(QuoteNotFound):
        execute_quote(conn, quote_id="nope", customer_id=funded, idempotency_key="k",
                      now=LATER, trace_id="t")
