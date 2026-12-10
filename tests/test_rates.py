from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import permutations

import httpx
import pytest
import respx
from hypothesis import given
from hypothesis import strategies as st

from fx_engine.config import Settings
from fx_engine.errors import RateSourceError, RatesStale
from fx_engine.money import Currency, all_in_rate
from fx_engine.rates import (
    OpenErApiProvider,
    RateSnapshot,
    fresh_rates,
    load_rates,
    refresh_rates,
    staleness_reason,
)

URL = "https://rates.test/latest/USD"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
PUBLISHED = NOW - timedelta(hours=2)
SETTINGS = Settings(rates_url=URL)

# JSON text, not a dict: the provider must parse the numbers itself.
BODY = (
    '{"result":"success","base_code":"USD","time_last_update_unix":%d,'
    '"rates":{"USD":1,"EUR":0.9213,"KES":129.15,"NGN":1545.32,"GBP":0.79}}'
    % int(PUBLISHED.timestamp())
)
ALL_PAIRS = list(permutations(Currency, 2))


def provider(retries=2):
    return OpenErApiProvider(URL, timeout_s=1, retries=retries, sleep=lambda _: None)


def body_with(**overrides):
    rates = {"USD": "1", "EUR": "0.9213", "KES": "129.15", "NGN": "1545.32"}
    rates.update(overrides)
    inner = ",".join(f'"{k}":{v}' for k, v in rates.items())
    return (
        '{"result":"success","base_code":"USD","time_last_update_unix":%d,"rates":{%s}}'
        % (int(PUBLISHED.timestamp()), inner)
    )


# --- provider ------------------------------------------------------------

@respx.mock
def test_fetch_parses_rates_as_exact_decimals():
    respx.get(URL).respond(200, text=BODY)
    mids, published = provider().fetch()
    assert mids[Currency.KES] == Decimal("129.15")
    assert all(type(v) is Decimal for v in mids.values())  # never float
    assert set(mids) == set(Currency)  # GBP ignored
    assert published == PUBLISHED


@respx.mock
def test_fetch_retries_transient_failures():
    route = respx.get(URL)
    route.side_effect = [httpx.ConnectTimeout("slow"), httpx.Response(503), httpx.Response(200, text=BODY)]
    mids, _ = provider(retries=2).fetch()
    assert route.call_count == 3
    assert mids[Currency.USD] == 1


@respx.mock
def test_fetch_gives_up_after_retries():
    route = respx.get(URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(RateSourceError):
        provider(retries=2).fetch()
    assert route.call_count == 3


@respx.mock
@pytest.mark.parametrize("body", [
    body_with(KES="0"),
    body_with(NGN="-5"),
    body_with(EUR='"0.92"'),          # string instead of number
    body_with(USD="1.01"),
    '{"result":"error","error-type":"quota-reached"}',
    BODY.replace('"base_code":"USD"', '"base_code":"EUR"'),
    BODY.replace('"KES":129.15,', ""),
])
def test_fetch_rejects_bad_payloads(body):
    respx.get(URL).respond(200, text=body)
    with pytest.raises(RateSourceError):
        provider().fetch()


# --- refresh & storage ----------------------------------------------------

@respx.mock
def test_refresh_stores_and_loads_round_trip(conn):
    respx.get(URL).respond(200, text=BODY)
    stored = refresh_rates(conn, provider(), SETTINGS, NOW)
    assert load_rates(conn) == stored
    assert stored.fetched_at == NOW and stored.published_at == PUBLISHED


@respx.mock
def test_refresh_failure_keeps_previous_rates(conn):
    respx.get(URL).respond(200, text=BODY)
    before = refresh_rates(conn, provider(), SETTINGS, NOW)
    respx.get(URL).mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(RateSourceError):
        refresh_rates(conn, provider(), SETTINGS, NOW + timedelta(minutes=10))
    assert load_rates(conn) == before


@respx.mock
def test_refresh_rejects_implausible_move_and_keeps_previous(conn):
    respx.get(URL).respond(200, text=BODY)
    before = refresh_rates(conn, provider(), SETTINGS, NOW)
    respx.get(URL).respond(200, text=body_with(NGN="1800.00"))  # +16.5%
    with pytest.raises(RateSourceError, match="NGN moved"):
        refresh_rates(conn, provider(), SETTINGS, NOW + timedelta(minutes=10))
    assert load_rates(conn) == before


@respx.mock
def test_force_accepts_large_move_and_logs_override(conn, caplog):
    respx.get(URL).respond(200, text=BODY)
    refresh_rates(conn, provider(), SETTINGS, NOW)
    respx.get(URL).respond(200, text=body_with(NGN="2200.00"))  # +42%
    after = refresh_rates(conn, provider(), SETTINGS, NOW + timedelta(minutes=10), force=True)
    assert after.mids[Currency.NGN] == Decimal("2200.00")
    assert load_rates(conn) == after
    assert any("overridden by operator" in r.message and r.levelname == "WARNING"
               for r in caplog.records)


@respx.mock
def test_force_never_skips_payload_validation(conn):
    respx.get(URL).respond(200, text=BODY)
    before = refresh_rates(conn, provider(), SETTINGS, NOW)
    respx.get(URL).respond(200, text=body_with(NGN="0"))
    with pytest.raises(RateSourceError):
        refresh_rates(conn, provider(), SETTINGS, NOW + timedelta(minutes=10), force=True)
    assert load_rates(conn) == before


@respx.mock
def test_refresh_accepts_move_within_limit(conn):
    respx.get(URL).respond(200, text=BODY)
    refresh_rates(conn, provider(), SETTINGS, NOW)
    respx.get(URL).respond(200, text=body_with(NGN="1650.00"))  # +6.8%
    after = refresh_rates(conn, provider(), SETTINGS, NOW + timedelta(minutes=10))
    assert after.mids[Currency.NGN] == Decimal("1650.00")


# --- staleness policy -----------------------------------------------------

@respx.mock
@pytest.mark.parametrize("elapsed, fresh", [
    (timedelta(minutes=59), True),
    (timedelta(minutes=61), False),   # fetch age > 1h
])
def test_fetch_age_limit(conn, elapsed, fresh):
    respx.get(URL).respond(200, text=BODY)
    refresh_rates(conn, provider(), SETTINGS, NOW)
    if fresh:
        fresh_rates(conn, SETTINGS, NOW + elapsed)
    else:
        with pytest.raises(RatesStale, match="last successful fetch"):
            fresh_rates(conn, SETTINGS, NOW + elapsed)


def test_published_age_limit():
    snap = RateSnapshot({c: Decimal(1) for c in Currency}, NOW - timedelta(hours=27), NOW, "t")
    assert "provider rates published" in staleness_reason(snap, SETTINGS, NOW)


def test_no_rates_is_stale(conn):
    with pytest.raises(RatesStale, match="no rates loaded"):
        fresh_rates(conn, SETTINGS, NOW)


# --- pricing: routing and spreads -----------------------------------------

MIDS = {Currency.USD: Decimal(1), Currency.EUR: Decimal("0.9213"),
        Currency.KES: Decimal("129.15"), Currency.NGN: Decimal("1545.32")}
BPS = SETTINGS.spreads_bps


def test_usd_leg_pays_one_spread():
    # USD->KES: 129.15 x (1 - 0.015) = 127.21275
    assert all_in_rate(MIDS[Currency.USD], MIDS[Currency.KES], BPS[Currency.USD],
                       BPS[Currency.KES]) == Decimal("127.212750000000")


def test_cross_pays_both_spreads_compounded():
    # KES->NGN = (1545.32 / 129.15) x 0.985 x 0.985
    exact = Fraction("1545.32") / Fraction("129.15") * Fraction("0.985") ** 2
    rate = all_in_rate(MIDS[Currency.KES], MIDS[Currency.NGN], BPS[Currency.KES], BPS[Currency.NGN])
    assert 0 <= exact - Fraction(rate) < Fraction(1, 10**12)


@pytest.mark.parametrize("frm, to", ALL_PAIRS)
def test_rate_never_exceeds_exact_formula(frm, to):
    exact = (Fraction(MIDS[to]) / Fraction(MIDS[frm])
             * (1 - Fraction(BPS[frm]) / 10000) * (1 - Fraction(BPS[to]) / 10000))
    rate = all_in_rate(MIDS[frm], MIDS[to], BPS[frm], BPS[to])
    assert 0 <= exact - Fraction(rate) < Fraction(1, 10**12)


mids_strategy = st.decimals(min_value=Decimal("0.0001"), max_value=Decimal("100000"), places=6)


@given(m_a=mids_strategy, m_b=mids_strategy, pair=st.sampled_from(ALL_PAIRS))
def test_round_trip_always_loses(m_a, m_b, pair):
    """A->B->A at quoted rates returns less than you started with: no arbitrage."""
    a, b = pair
    rate_ab = all_in_rate(m_a, m_b, BPS[a], BPS[b])
    rate_ba = all_in_rate(m_b, m_a, BPS[b], BPS[a])
    assert rate_ab * rate_ba < 1
