"""Reproductions for REVIEW.md. Each test PASSES while the bug is present.

    pytest review/ -v

Imports the unmodified planted_bugs/ modules; only the DB path is redirected.
"""

import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import db
import pytest
from fx import FXEngine
from rates import RateProvider


@pytest.fixture
def provider():
    return RateProvider()


@pytest.fixture
def engine(provider):
    return FXEngine(provider)


def rows(sql, *args):
    with db.get_db() as conn:
        return conn.execute(sql, args).fetchone()[0]


# 2. Cross pairs are priced ~17,000x too high -------------------------------

def test_bug2_cross_pair_rate_is_off_by_four_orders_of_magnitude(engine):
    fair_mid = Decimal("1480.00") / Decimal("129.50")  # ~11.43 NGN per KES
    rate = engine._effective_rate("KES", "NGN")
    assert rate > fair_mid * 10_000                      # 193,581 NGN per KES
    assert engine._effective_rate("NGN", "KES") == rate  # and both directions agree


# 3. Spread favours the customer: risk-free round trip ---------------------

def test_bug3_round_trip_makes_money(engine):
    start = amount = Decimal("1000")
    for _ in range(3):
        amount = amount * engine._effective_rate("USD", "KES")
        amount = amount * engine._effective_rate("KES", "USD")
    assert amount > start * Decimal("1.015")  # +0.5% per loop, no risk


def test_bug3_direct_pair_pays_above_mid_and_inverse_has_no_spread(engine):
    assert engine._effective_rate("USD", "KES") > Decimal("129.50")      # mid x 1.005
    assert engine._effective_rate("KES", "USD") == 1 / Decimal("129.50")  # exactly mid


# 1. Concurrent executes of one quote all succeed --------------------------

def test_bug1_parallel_executes_double_spend(engine, monkeypatch):
    """Deterministic: both threads pass the 'already executed?' check before
    either writes. execute_quote calls _effective_rate between that check and
    its UPDATE, so a slow rate lookup is all it takes to open the window.
    Without the barrier, 20 plain threads double-executed in 2 of 3 trials."""
    quote = engine.generate_quote("USD", "KES", Decimal("100"))
    in_window = threading.Barrier(2, timeout=5)
    real_rate = engine._effective_rate

    def slow_rate(*args):
        in_window.wait()  # both requests have read executed = 0
        return real_rate(*args)

    monkeypatch.setattr(engine, "_effective_rate", slow_rate)
    successes = []
    threads = [threading.Thread(target=lambda: successes.append(engine.execute_quote(quote.id)))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(successes) == 2
    assert rows("SELECT COUNT(*) FROM transactions WHERE quote_id = ?", quote.id) == 2


# 4. Execute ignores the quoted rate ----------------------------------------

def test_bug4_execute_reprices_at_current_rate(engine, provider):
    quote = engine.generate_quote("USD", "KES", Decimal("100"))
    provider._rates["USD/KES"] = {"buy": Decimal("100"), "sell": Decimal("100")}
    result = engine.execute_quote(quote.id)
    assert quote.final_amount == Decimal("13014.75")
    assert Decimal(result["final_amount"]) == Decimal("10000.00")


# 5. Idempotency key is not bound to the request -----------------------------

def test_bug5_key_reuse_returns_another_quotes_receipt(engine):
    q1 = engine.generate_quote("USD", "EUR", Decimal("50"))
    q2 = engine.generate_quote("USD", "KES", Decimal("999"))
    engine.execute_quote(q1.id, idempotency_key="k")
    receipt = engine.execute_quote(q2.id, idempotency_key="k")
    assert receipt["quote_id"] == q1.id                                   # wrong receipt
    assert rows("SELECT executed FROM quotes WHERE id = ?", q2.id) == 0  # q2 never ran


def test_bug5_parallel_same_key_retries_error_instead_of_replaying(engine):
    quote = engine.generate_quote("USD", "KES", Decimal("10"))
    barrier, errors = threading.Barrier(10), []

    def attempt():
        barrier.wait()
        try:
            engine.execute_quote(quote.id, idempotency_key="same")
        except Exception as exc:  # surfaces as HTTP 500 via app.py's handler
            errors.append(type(exc).__name__)

    threads = [threading.Thread(target=attempt) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert "IntegrityError" in errors
    assert rows("SELECT COUNT(*) FROM transactions WHERE quote_id = ?", quote.id) == 1


def test_bug5_retry_without_key_cannot_learn_the_outcome(engine):
    quote = engine.generate_quote("USD", "KES", Decimal("10"))
    engine.execute_quote(quote.id)  # response lost (e.g. client timeout)
    with pytest.raises(ValueError, match="already executed"):
        engine.execute_quote(quote.id)


# 6. Rates are never refreshed, but report themselves fresh -----------------

def test_bug6_refresh_moves_timestamp_without_new_data(provider):
    before_rates, before_ts = provider.snapshot(), provider.last_updated_iso()
    provider.refresh()
    assert provider.snapshot() == before_rates
    assert provider.last_updated_iso() > before_ts


# 7. Float arithmetic in the quote path (large amounts only) ----------------

def test_bug7_quote_and_execute_disagree_on_large_amounts(engine):
    quote = engine.generate_quote("USD", "NGN", Decimal("8166210178.41"))
    executed = Decimal(engine.execute_quote(quote.id)["final_amount"])
    assert executed != quote.final_amount  # same rate, different amount


def test_bug7_no_drift_at_ordinary_sizes(engine):
    """Severity context: below ~10M USD the float path agrees with Decimal."""
    quote = engine.generate_quote("USD", "NGN", Decimal("250000.37"))
    assert Decimal(engine.execute_quote(quote.id)["final_amount"]) == quote.final_amount


# 8. Malformed input becomes a 500, not a 400 -------------------------------

@pytest.mark.parametrize("raw", ["NaN", "Infinity"])
def test_bug8_non_finite_amounts_raise_non_valueerror(engine, raw):
    # app.py only maps ValueError to 400; these escape to the 500 handler.
    with pytest.raises(InvalidOperation):
        engine.generate_quote("USD", "KES", Decimal(raw))


# 11. Expiry boundary --------------------------------------------------------

def test_bug11_quote_is_executable_at_exactly_expires_at(engine, monkeypatch):
    import fx

    quote = engine.generate_quote("USD", "KES", Decimal("10"))

    class FrozenAtExpiry(datetime):
        @classmethod
        def now(cls, tz=None):
            return quote.expires_at

    monkeypatch.setattr(fx, "datetime", FrozenAtExpiry)
    assert engine.execute_quote(quote.id)["quote_id"] == quote.id
