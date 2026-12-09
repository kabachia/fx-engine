from decimal import ROUND_DOWN, Decimal
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fx_engine.errors import (
    AmountTooLarge,
    AmountTooSmall,
    InvalidAmount,
    UnsupportedCurrency,
)
from fx_engine.money import (
    DEAL_LIMITS,
    MINOR_UNITS,
    Currency,
    convert,
    format_amount,
    from_minor,
    parse_amount,
    parse_currency,
    quantize_rate,
    to_minor,
)

currencies = st.sampled_from(list(Currency))
minor_amounts = st.integers(min_value=1, max_value=10**15)
rates = st.decimals(
    min_value=Decimal("0.000001"), max_value=Decimal("100000"),
    allow_nan=False, allow_infinity=False, places=12,
)


# --- parsing -------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("100", Decimal("100.00")),
    ("100.5", Decimal("100.50")),
    ("0.01", Decimal("0.01")),
    ("100.500", Decimal("100.50")),  # trailing zero is not extra precision
    (" 42.10 ", Decimal("42.10")),
])
def test_parse_amount_accepts_valid(raw, expected):
    assert parse_amount(raw, Currency.USD) == expected


@pytest.mark.parametrize("raw", [
    "100.001", "0.009", "0", "-5", "abc", "", "NaN", "Infinity", "1e-3",
])
def test_parse_amount_rejects_invalid(raw):
    with pytest.raises(InvalidAmount):
        parse_amount(raw, Currency.USD)


@pytest.mark.parametrize("raw", [100.5, 100, None])
def test_parse_amount_rejects_non_strings(raw):
    # Floats must never reach the money layer, even if they look harmless.
    with pytest.raises(InvalidAmount):
        parse_amount(raw, Currency.USD)


@pytest.mark.parametrize("currency", list(Currency))
def test_parse_amount_enforces_deal_limit(currency):
    limit = DEAL_LIMITS[currency]
    assert parse_amount(str(limit), currency) == limit
    with pytest.raises(AmountTooLarge):
        parse_amount(str(limit + Decimal("0.01")), currency)
    with pytest.raises(AmountTooLarge):
        parse_amount("1e40", currency)


def test_parse_currency():
    assert parse_currency("KES") is Currency.KES
    with pytest.raises(UnsupportedCurrency):
        parse_currency("GBP")


# --- minor units ---------------------------------------------------------

@given(minor=minor_amounts, currency=currencies)
def test_minor_units_round_trip(minor, currency):
    amount = from_minor(minor, currency)
    assert to_minor(amount, currency) == minor
    assert Decimal(format_amount(amount, currency)) == amount


def test_to_minor_refuses_fractional_minor_units():
    with pytest.raises(InvalidAmount):
        to_minor(Decimal("1.005"), Currency.USD)


# --- rates and conversion -----------------------------------------------

def test_quantize_rate_truncates_to_12dp():
    assert quantize_rate(Decimal("129.1234567890129")) == Decimal("129.123456789012")


@pytest.mark.parametrize("bad", [Decimal(0), Decimal(-1), Decimal("NaN")])
def test_quantize_rate_rejects_non_positive(bad):
    with pytest.raises(ValueError):
        quantize_rate(bad)


@given(minor=minor_amounts, rate=rates, src=currencies, dst=currencies)
def test_convert_rounds_down_by_less_than_one_minor_unit(minor, rate, src, dst):
    amount = from_minor(minor, src)
    exact = Fraction(amount) * Fraction(rate)  # exact reference, no context
    unit = Fraction(from_minor(1, dst))
    try:
        payout = convert(amount, rate, dst)
    except AmountTooSmall:
        assert exact < unit
        return
    assert Fraction(payout) <= exact, "rounding must never favour the customer"
    assert exact - Fraction(payout) < unit
    assert -payout.as_tuple().exponent == MINOR_UNITS[dst]


def test_convert_never_loses_precision_on_large_amounts():
    # 10^15 x 12-dp rate needs ~31 significant digits, beyond Decimal's
    # default 28; a default-context multiply would round silently.
    amount = Decimal("999999999999999.99")
    rate = Decimal("1.000000000001")
    # exact product: 1000000000000999.98999999999999
    assert convert(amount, rate, Currency.KES) == Decimal("1000000000000999.98")
    naive = (amount * rate).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    assert naive == Decimal("1000000000000999.99"), "default context over-pays"


def test_convert_too_small():
    with pytest.raises(AmountTooSmall):
        convert(Decimal("0.01"), Decimal("0.5"), Currency.USD)
