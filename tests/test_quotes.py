import math
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import permutations

import pytest
from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st

from fx_engine.accounts import create_customer
from fx_engine.errors import (
    AmountTooLarge,
    AmountTooSmall,
    CustomerNotFound,
    InvalidAmount,
    QuoteNotFound,
    RatesStale,
    SameCurrency,
    UnsupportedCurrency,
)
from fx_engine.money import DEAL_LIMITS, MINOR_UNITS, Currency
from fx_engine.quotes import create_quote, get_quote
from tests.conftest import NOW

ALL_PAIRS = list(permutations(Currency, 2))


def quote(conn, settings, customer, frm="USD", to="KES", amount="100", now=NOW):
    return create_quote(conn, settings, customer_id=customer, from_currency=frm,
                        to_currency=to, amount=amount, now=now, trace_id="trace-1")


@pytest.fixture
def customer(conn):
    return create_customer(conn)


def test_quote_fields(conn, settings, rates, customer):
    q = quote(conn, settings, customer, "USD", "KES", "100")
    assert q.rate == Decimal("127.212750000000")       # 129.15 x (1 - 0.015)
    assert q.source_amount == Decimal("100.00")
    assert q.target_amount == Decimal("12721.27")      # 12721.275 rounded DOWN
    assert q.expires_at - q.created_at == timedelta(seconds=60)
    assert q.rates_as_of == rates.published_at
    assert q.status == "OPEN" and q.trace_id == "trace-1"


def test_quote_is_persisted_exactly(conn, settings, rates, customer):
    q = quote(conn, settings, customer, "NGN", "EUR", "250000.55")
    assert get_quote(conn, q.id) == q


def test_quote_expiry_boundary(conn, settings, rates, customer):
    q = quote(conn, settings, customer)
    assert not q.is_expired(NOW + timedelta(seconds=59, microseconds=999999))
    assert q.is_expired(NOW + timedelta(seconds=60))  # expired iff now >= expires_at


@pytest.mark.parametrize("frm, to, amount, error", [
    ("USD", "USD", "100", SameCurrency),
    ("GBP", "USD", "100", UnsupportedCurrency),
    ("USD", "KES", "100.001", InvalidAmount),
    ("USD", "KES", "-1", InvalidAmount),
    ("USD", "KES", "1000000.01", AmountTooLarge),
])
def test_invalid_requests(conn, settings, rates, customer, frm, to, amount, error):
    with pytest.raises(error):
        quote(conn, settings, customer, frm, to, amount)


def test_unknown_customer(conn, settings, rates):
    with pytest.raises(CustomerNotFound):
        quote(conn, settings, "ghost")


def test_stale_rates_refuse_quotes(conn, settings, rates, customer):
    with pytest.raises(RatesStale):
        quote(conn, settings, customer, now=NOW + timedelta(hours=1, seconds=1))


def test_unknown_quote(conn):
    with pytest.raises(QuoteNotFound):
        get_quote(conn, "nope")


@hyp_settings(suppress_health_check=[HealthCheck.function_scoped_fixture], max_examples=200)
@given(pair=st.sampled_from(ALL_PAIRS), data=st.data())
def test_every_pair_pays_round_down_of_source_times_rate(conn, settings, rates, customer, pair, data):
    """I5 at quote time: target == ROUND_DOWN(source x rate), for every pair."""
    frm, to = pair
    minor = data.draw(st.integers(min_value=1, max_value=int(DEAL_LIMITS[frm] * 100)))
    amount = str(Decimal(minor).scaleb(-MINOR_UNITS[frm]))
    try:
        q = quote(conn, settings, customer, frm.value, to.value, amount)
    except AmountTooSmall:
        return
    # Exact reference: floor(source x rate x 100) minor units.
    expected_minor = math.floor(Fraction(q.source_amount) * Fraction(q.rate) * 100)
    assert q.target_amount == Decimal(expected_minor).scaleb(-MINOR_UNITS[to])
    assert get_quote(conn, q.id) == q
