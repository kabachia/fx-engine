import json
import logging
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from fx_engine.api import create_app
from fx_engine.config import Settings
from fx_engine.errors import RateSourceError
from fx_engine.money import Currency
from fx_engine.observability import JsonFormatter
from tests.conftest import MIDS, NOW, FakeProvider


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


class FlakyProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.down = False

    def fetch(self):
        if self.down:
            raise RateSourceError("rate source unreachable: ConnectError('down')")
        return super().fetch()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def provider():
    return FlakyProvider()


@pytest.fixture
def client(settings, provider, clock):
    app = create_app(settings, provider=provider, clock=clock, run_refresh_loop=False)
    with TestClient(app) as c:
        assert c.post("/rates/refresh").status_code == 200
        yield c


@pytest.fixture
def customer(client):
    cid = client.post("/customers").json()["customer_id"]
    client.post(f"/customers/{cid}/credit", json={"currency": "USD", "amount": "1000.00"})
    return cid


def quote(client, customer, amount="100", frm="USD", to="KES", **headers):
    return client.post("/quotes", headers=headers, json={
        "customer_id": customer, "from_currency": frm, "to_currency": to, "amount": amount,
    })


def execute(client, quote_id, customer, key="k1", **headers):
    if key is not None:
        headers["Idempotency-Key"] = key
    return client.post(f"/quotes/{quote_id}/execute", headers=headers,
                       json={"customer_id": customer})


# --- happy path ------------------------------------------------------------

def test_quote_then_execute(client, customer):
    q = quote(client, customer)
    assert q.status_code == 201
    body = q.json()
    assert body["rate"] == "127.212750000000"
    assert body["source_amount"] == "100.00" and body["target_amount"] == "12721.27"

    r = execute(client, body["quote_id"], customer)
    assert r.status_code == 200
    assert "Idempotent-Replayed" not in r.headers
    assert r.json()["credited"] == {"currency": "KES", "amount": "12721.27"}

    balances = client.get(f"/customers/{customer}/balances").json()["balances"]
    assert balances == {"USD": "900.00", "EUR": "0.00", "KES": "12721.27", "NGN": "0.00"}


def test_parallel_requests_never_500(client, customer):
    """Found by scripts/demo_concurrency.py: FastAPI runs a dependency's setup,
    the endpoint and its teardown on different threads under load."""
    from concurrent.futures import ThreadPoolExecutor

    qid = quote(client, customer).json()["quote_id"]
    with ThreadPoolExecutor(max_workers=20) as pool:
        statuses = list(pool.map(lambda i: execute(client, qid, customer, key=f"p{i}").status_code,
                                 range(40)))
    assert sorted(set(statuses)) == [200, 409], statuses
    assert statuses.count(200) == 1


def test_retry_replays_with_header(client, customer):
    qid = quote(client, customer).json()["quote_id"]
    first = execute(client, qid, customer, key="retry")
    second = execute(client, qid, customer, key="retry")
    assert second.status_code == 200
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json() == first.json()


# --- error mapping ---------------------------------------------------------

@pytest.mark.parametrize("payload, code", [
    ({"amount": "100.001"}, "INVALID_AMOUNT"),
    ({"amount": "1000000.01"}, "AMOUNT_TOO_LARGE"),
    ({"frm": "GBP"}, "UNSUPPORTED_CURRENCY"),
    ({"to": "USD"}, "SAME_CURRENCY"),
])
def test_quote_validation_errors_are_400(client, customer, payload, code):
    r = quote(client, customer, **payload)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == code


def test_numeric_amount_is_rejected_not_coerced(client, customer):
    r = client.post("/quotes", json={"customer_id": customer, "from_currency": "USD",
                                     "to_currency": "KES", "amount": 100.1})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_unknown_customer_is_404(client):
    r = quote(client, "ghost")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "CUSTOMER_NOT_FOUND")


@pytest.mark.parametrize("key", [None, ""])
def test_missing_idempotency_key_is_400(client, customer, key):
    qid = quote(client, customer).json()["quote_id"]
    r = execute(client, qid, customer, key=key)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "MISSING_IDEMPOTENCY_KEY")


def test_execute_error_statuses(client, customer, clock):
    qid = quote(client, customer).json()["quote_id"]
    assert execute(client, "nope", customer).status_code == 404
    assert execute(client, qid, customer, key="a").status_code == 200
    assert execute(client, qid, customer, key="b").json()["error"]["code"] == "QUOTE_ALREADY_EXECUTED"
    assert execute(client, quote(client, customer).json()["quote_id"], customer,
                   key="a").status_code == 409  # key reused for another quote

    big = quote(client, customer, "950").json()["quote_id"]
    r = execute(client, big, customer, key="c")
    assert (r.status_code, r.json()["error"]["code"]) == (422, "INSUFFICIENT_FUNDS")

    expiring = quote(client, customer).json()["quote_id"]
    clock.now += timedelta(seconds=60)
    r = execute(client, expiring, customer, key="d")
    assert (r.status_code, r.json()["error"]["code"]) == (410, "QUOTE_EXPIRED")


def test_credit_is_capped_at_deal_limit(client, customer):
    r = client.post(f"/customers/{customer}/credit",
                    json={"currency": "USD", "amount": "1000000.01"})
    assert (r.status_code, r.json()["error"]["code"]) == (400, "AMOUNT_TOO_LARGE")


# --- rate-source failure ---------------------------------------------------

def test_refresh_failure_is_502_and_keeps_quoting(client, customer, provider, clock):
    provider.down = True
    clock.now += timedelta(minutes=30)
    r = client.post("/rates/refresh")
    assert r.status_code == 502
    err = r.json()["error"]
    assert err["code"] == "RATE_SOURCE_ERROR"
    assert err["rates_fetched_at"] == NOW.isoformat()
    assert quote(client, customer).status_code == 201  # last good rates, within 1h
    assert client.get("/healthz").json()["status"] == "ok"


def test_stale_rates_refuse_quotes_and_degrade_health(client, customer, provider, clock):
    qid = quote(client, customer).json()["quote_id"]
    provider.down = True
    clock.now += timedelta(hours=1, seconds=1)
    r = quote(client, customer)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "RATES_STALE")
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["status"] == "degraded"
    assert "last successful fetch" in health.json()["rates"]["stale"]
    # Quote from before the outage has expired (60s); a fresh one can't be made.
    assert execute(client, qid, customer).status_code == 410


def test_force_refresh_accepts_large_move(client, provider):
    provider.mids = {**MIDS, Currency.NGN: MIDS[Currency.NGN] * 2}
    r = client.post("/rates/refresh")
    assert r.status_code == 502 and "NGN moved" in r.json()["error"]["message"]
    r = client.post("/rates/refresh?force=true")
    assert r.status_code == 200
    assert r.json()["mid"]["NGN"] == str(MIDS[Currency.NGN] * 2)


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_background_loop_loads_rates_on_startup(settings, provider, clock):
    """The real loop, not a manual refresh: found by smoke test, missed by unit tests."""
    app = create_app(settings, provider=provider, clock=clock, run_refresh_loop=True)
    with TestClient(app) as c:
        assert wait_for(lambda: c.get("/healthz").json()["status"] == "ok")


def test_background_loop_survives_unexpected_errors(settings, clock, caplog):
    class Broken(FakeProvider):
        calls = 0

        def fetch(self):
            Broken.calls += 1
            raise ValueError("bug, not a RateSourceError")

    fast = Settings(db_path=settings.db_path, refresh_interval=timedelta(milliseconds=20))
    app = create_app(fast, provider=Broken(), clock=clock, run_refresh_loop=True)
    with TestClient(app):
        assert wait_for(lambda: Broken.calls >= 3), "loop died after the first error"
    assert any(r.getMessage() == "scheduled rate refresh crashed" for r in caplog.records)


def test_rates_lists_all_12_quoted_pairs(client):
    body = client.get("/rates").json()
    assert len(body["quoted"]) == 12 and body["stale"] is None


# --- observability ---------------------------------------------------------

def test_trace_id_is_echoed_and_generated(client, customer):
    r = quote(client, customer, **{"X-Request-ID": "client-trace-123"})
    assert r.headers["X-Request-ID"] == "client-trace-123"
    generated = quote(client, customer).headers["X-Request-ID"]
    assert len(generated) == 32
    unsafe = quote(client, customer, **{"X-Request-ID": 'bad"value\n'}).headers["X-Request-ID"]
    assert unsafe != 'bad"value\n'


def test_unknown_route_uses_error_format(client):
    r = client.get("/nope", headers={"X-Request-ID": "lost"})
    assert r.status_code == 404
    assert r.json()["error"] == {"code": "NOT_FOUND", "message": "Not Found", "trace_id": "lost"}


def test_error_body_carries_trace_id(client):
    r = client.post("/quotes", headers={"X-Request-ID": "err-trace"}, json={})
    assert r.json()["error"]["trace_id"] == "err-trace"


def test_execute_log_links_back_to_quote_trace(client, customer, caplog):
    caplog.set_level(logging.INFO)
    qid = quote(client, customer, **{"X-Request-ID": "trace-quote"}).json()["quote_id"]
    execute(client, qid, customer, **{"X-Request-ID": "trace-exec"})
    executed = [r for r in caplog.records if r.getMessage() == "quote executed"]
    assert len(executed) == 1
    assert executed[0].trace_id == "trace-exec"
    assert executed[0].quote_trace_id == "trace-quote"


def test_json_log_format():
    record = logging.makeLogRecord({"msg": "quote executed", "levelname": "INFO",
                                    "name": "fx", "trace_id": "t1", "quote_id": "q1"})
    line = json.loads(JsonFormatter().format(record))
    assert line["msg"] == "quote executed" and line["trace_id"] == "t1"
    assert line["quote_id"] == "q1"


def test_unhandled_error_is_500_with_trace_id(settings, provider, clock, monkeypatch):
    app = create_app(settings, provider=provider, clock=clock, run_refresh_loop=False)
    monkeypatch.setattr("fx_engine.api.accounts.create_customer",
                        lambda conn: (_ for _ in ()).throw(RuntimeError("boom")))
    with TestClient(app) as c:
        r = c.post("/customers", headers={"X-Request-ID": "boom-trace"})
    assert r.status_code == 500
    assert r.json()["error"] == {"code": "INTERNAL_ERROR", "message": "internal error",
                                 "trace_id": "boom-trace"}


def test_healthz_and_metrics(client, customer):
    assert client.get("/healthz").json() == {
        "status": "ok", "db": "ok",
        "rates": {"stale": None, "fetched_at": NOW.isoformat(),
                  "published_at": (NOW - timedelta(hours=2)).isoformat()},
    }
    qid = quote(client, customer).json()["quote_id"]
    execute(client, qid, customer)
    execute(client, qid, customer)                  # replay
    execute(client, qid, customer, key="other")     # already executed
    text = client.get("/metrics").text
    assert 'fx_quotes_created_total{pair="USD/KES"} 1.0' in text
    assert 'fx_executes_total{outcome="executed"} 1.0' in text
    assert 'fx_executes_total{outcome="replayed"} 1.0' in text
    assert 'fx_executes_total{outcome="QUOTE_ALREADY_EXECUTED"} 1.0' in text
    assert 'fx_rates_age_seconds{clock="published"} 7200.0' in text
    assert "fx_rates_stale 0.0" in text
