"""Currencies, amounts and rounding. The only module allowed to quantize.

Rules come from SPEC.md "Money & rounding": Decimal only, inputs with
sub-minor-unit precision are rejected, rates are cut to 12 dp and payouts
to the destination's minor unit, both with ROUND_DOWN.
"""

from decimal import ROUND_DOWN, Context, Decimal, Inexact, InvalidOperation
from enum import StrEnum

from fx_engine.errors import (
    AmountTooLarge,
    AmountTooSmall,
    InvalidAmount,
    UnsupportedCurrency,
)


class Currency(StrEnum):
    USD = "USD"
    EUR = "EUR"
    KES = "KES"
    NGN = "NGN"


MINOR_UNITS: dict[Currency, int] = {
    Currency.USD: 2,
    Currency.EUR: 2,
    Currency.KES: 2,
    Currency.NGN: 2,
}

# Per-quote deal limit on the source amount (SPEC.md), ~USD 1M equivalent.
DEAL_LIMITS: dict[Currency, Decimal] = {
    Currency.USD: Decimal("1000000.00"),
    Currency.EUR: Decimal("1000000.00"),
    Currency.KES: Decimal("1000000000.00"),
    Currency.NGN: Decimal("1000000000.00"),
}

RATE_PLACES = 12
_RATE_QUANTUM = Decimal(1).scaleb(-RATE_PLACES)

# Arithmetic is done in a context wide enough to be exact, with Inexact
# trapped, so precision is never lost silently. Rounding happens only in
# explicit quantize() calls, which use _ROUND.
_EXACT = Context(prec=60, rounding=ROUND_DOWN, traps=[InvalidOperation, Inexact])
_ROUND = Context(prec=60, rounding=ROUND_DOWN, traps=[InvalidOperation])


def parse_currency(value: str) -> Currency:
    try:
        return Currency(value)
    except ValueError:
        raise UnsupportedCurrency(f"unsupported currency: {value!r}") from None


def _quantum(currency: Currency) -> Decimal:
    return Decimal(1).scaleb(-MINOR_UNITS[currency])


def parse_amount(value: str, currency: Currency) -> Decimal:
    """Parse a client-supplied amount string. Never rounds: rejects instead."""
    if not isinstance(value, str):
        raise InvalidAmount("amount must be a decimal string")
    try:
        amount = Decimal(value.strip())
    except InvalidOperation:
        raise InvalidAmount(f"not a decimal number: {value!r}") from None
    if not amount.is_finite() or amount <= 0:
        raise InvalidAmount("amount must be a positive finite number")
    if amount > DEAL_LIMITS[currency]:
        raise AmountTooLarge(f"amount exceeds the {currency} deal limit of {DEAL_LIMITS[currency]}")
    quantum = _quantum(currency)
    try:
        exact = amount.quantize(quantum, context=_EXACT)
    except Inexact:
        raise InvalidAmount(
            f"{currency} allows at most {MINOR_UNITS[currency]} decimal places"
        ) from None
    return exact


def to_minor(amount: Decimal, currency: Currency) -> int:
    """Exact conversion to integer minor units; raises if not exact."""
    scaled = amount.scaleb(MINOR_UNITS[currency], context=_EXACT)
    if scaled != scaled.to_integral_value():
        raise InvalidAmount(f"{amount} is not a whole number of {currency} minor units")
    return int(scaled)


def from_minor(minor: int, currency: Currency) -> Decimal:
    return Decimal(minor).scaleb(-MINOR_UNITS[currency], context=_EXACT)


def quantize_rate(rate: Decimal) -> Decimal:
    if not rate.is_finite() or rate <= 0:
        raise ValueError(f"rate must be positive and finite, got {rate}")
    return rate.quantize(_RATE_QUANTUM, context=_ROUND)


_BPS = Decimal(10000)


def all_in_rate(mid_from: Decimal, mid_to: Decimal, bps_from: Decimal, bps_to: Decimal) -> Decimal:
    """Customer rate F->T via USD: (m_T / m_F) x (1 - s_F) x (1 - s_T), cut to 12 dp.

    `mid_X` is units of X per 1 USD; `bps_X` is X's half-spread vs USD. Every
    step rounds down, so the result never exceeds the exact formula.
    """
    keep_from = _ROUND.subtract(1, _ROUND.divide(bps_from, _BPS))
    keep_to = _ROUND.subtract(1, _ROUND.divide(bps_to, _BPS))
    cross = _ROUND.divide(mid_to, mid_from)
    return quantize_rate(_ROUND.multiply(_ROUND.multiply(cross, keep_from), keep_to))


def convert(amount: Decimal, rate: Decimal, to: Currency) -> Decimal:
    """Payout for `amount` at `rate`, rounded down to `to`'s minor unit."""
    exact = _EXACT.multiply(amount, rate)
    payout = exact.quantize(_quantum(to), context=_ROUND)
    if payout <= 0:
        raise AmountTooSmall(f"converted amount is below one {to} minor unit")
    return payout


def format_amount(amount: Decimal, currency: Currency) -> str:
    return str(amount.quantize(_quantum(currency), context=_EXACT))
