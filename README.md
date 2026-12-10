# FX Engine

Currency conversion between **USD, EUR, KES and NGN** with per-customer
balances. You get a quote that is valid for 60 seconds, then execute it
atomically and idempotently. Built with Python 3.12+, FastAPI and SQLite.

| Document | What it is |
|---|---|
| [`SPEC.md`](SPEC.md) | The spec, written before the code: rounding, routing, invariants I1–I5, failure policy |
| [`CLAUDE.md`](CLAUDE.md) | The rules the coding agent worked under |
| [`DECISIONS.md`](DECISIONS.md) | Trade-offs, what I decided vs delegated, what the AI got wrong |
| [`REVIEW.md`](REVIEW.md) | Code review of `planted_bugs/`, with runnable reproductions in `review/` |

## Setup

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

## Run it

```bash
uvicorn --factory fx_engine.api:main          # http://127.0.0.1:8000/docs
```

On startup the app fetches live rates from `open.er-api.com` (free, no API
key), then refreshes every 10 minutes. Until the first fetch succeeds, quotes
return `503 RATES_STALE`. That's deliberate: the app never quotes without
rates. Configuration comes from environment variables: `FX_DB_PATH` (default
`fx.db`) and `FX_RATES_URL`.

```bash
curl -s -XPOST localhost:8000/customers                     # -> {"customer_id": "..."}
curl -s -XPOST localhost:8000/customers/$CID/credit \
     -H 'content-type: application/json' -d '{"currency":"USD","amount":"500"}'
curl -s -XPOST localhost:8000/quotes -H 'content-type: application/json' \
     -d "{\"customer_id\":\"$CID\",\"from_currency\":\"USD\",\"to_currency\":\"NGN\",\"amount\":\"100\"}"
curl -s -XPOST localhost:8000/quotes/$QID/execute -H 'content-type: application/json' \
     -H 'Idempotency-Key: my-key-1' -d "{\"customer_id\":\"$CID\"}"
```

| Endpoint | Purpose |
|---|---|
| `POST /customers` | Create a customer |
| `GET /customers/{id}/balances` | Balances in all four currencies |
| `POST /customers/{id}/credit` | Test fixture: add funds (capped at the deal limit) |
| `POST /quotes` | Quote: rate, both amounts, `expires_at` (+60 s), `rates_as_of` |
| `POST /quotes/{id}/execute` | Execute. `Idempotency-Key` header required; a replay returns `Idempotent-Replayed: true` |
| `GET /rates`, `POST /rates/refresh[?force=true]` | Rates (mid plus all 12 quoted pairs); manual refresh and operator override |
| `GET /healthz`, `GET /metrics` | Health (`ok` / `degraded` / `down`) and Prometheus metrics |

Amounts are JSON **strings**. If you send a number, the request is rejected
rather than converted, because floats never touch money.

## Tests and evidence

```bash
pytest                               # 132 tests: unit, property (Hypothesis), concurrency, API
python scripts/demo_concurrency.py   # parallel HTTP against 4 worker processes
python scripts/demo_rate_failure.py  # provider down / slow / garbage / stale / big move
pytest review/ -v                    # reproductions of the planted bugs (see REVIEW.md)
```

Neither demo needs network access. Each starts the real app with `uvicorn`
against a local fake of the rates API, so the real provider, retry and
validation code all run. Each prints PASS/FAIL per check and exits non-zero
on any failure.

| Requirement | Evidence |
|---|---|
| Decimal precision | `tests/test_money.py`, `test_rates.py`, `test_quotes.py`: property tests over random amounts and all 12 pairs, checked against exact `Fraction` arithmetic |
| Concurrency on execute | `test_i1_parallel_execute_succeeds_exactly_once`, plus `demo_concurrency.py` |
| Idempotency | `test_i2_*`, including 20 parallel same-key retries |
| Atomic two-leg execute | `test_i3_*` (insufficient funds, parallel overdraw); `test_i4_*`: an injected exception, and a **real `os._exit` in a child process** between the debit and the credit |
| Rate-source failure | `tests/test_rates.py`, `test_api.py`, `demo_rate_failure.py` |
| Observability | `test_api.py` (trace IDs, quote→execute link, metrics), plus the log sample below |

The execute tests were committed failing before the implementation existed
(see `git log`). They were also checked against deliberately broken versions
of the code: with `BEGIN IMMEDIATE` removed, the concurrency tests fail.

### Concurrency demo output (100 parallel requests)

```
server: 4 worker processes, one SQLite file; 100 parallel requests

1. I1 - one quote, 100 parallel executes, 100 different idempotency keys
   responses: {409: 99, 200: 1}   p50 70 ms, p95 141 ms, max 180 ms
2. I2 - one quote, 100 parallel retries with the SAME idempotency key
   responses: {200: 100}, executed 1, replayed 99   p50 53 ms, p95 95 ms, max 173 ms
3. I3 - 10 quotes of 300 USD executed in parallel against 1000 USD
   responses: {422: 7, 200: 3}   p50 21 ms, p95 29 ms, max 30 ms

ALL CHECKS PASSED
```

### Example logs: one quote, its execute, and a retry

JSON lines on stdout, from a run against live rates. Every line carries a
`trace_id`, taken from the caller's `X-Request-ID` or generated. The execute
line also carries `quote_trace_id`, which links it back to the request that
created the quote:

```json
{"ts": "2026-12-10T15:49:49.127727+00:00", "level": "INFO", "logger": "fx_engine.api", "msg": "rates refreshed", "trace_id": "f632ba2a4ac144dab8a03507e2ca4725", "published_at": "2026-12-10 00:02:32+00:00", "forced": false}
{"ts": "2026-12-10T15:49:49.622367+00:00", "level": "INFO", "logger": "fx_engine.api", "msg": "quote created", "trace_id": "demo-quote", "quote_id": "1ce5fd54-0c63-42c8-96ee-8243e1a1969b", "pair": "USD/NGN", "source_amount": "100.00", "rate": "1353.982093350000"}
{"ts": "2026-12-10T15:49:49.623259+00:00", "level": "INFO", "logger": "fx_engine.api", "msg": "request", "trace_id": "demo-quote", "method": "POST", "route": "/quotes", "status": 201, "duration_ms": 5.66}
{"ts": "2026-12-10T15:49:49.700561+00:00", "level": "INFO", "logger": "fx_engine.execute", "msg": "quote executed", "trace_id": "demo-exec-1", "quote_trace_id": "demo-quote", "quote_id": "1ce5fd54-0c63-42c8-96ee-8243e1a1969b", "transaction_id": "f3d43a93-de86-4458-a879-bcbbcf1bf257"}
{"ts": "2026-12-10T15:49:49.701260+00:00", "level": "INFO", "logger": "fx_engine.api", "msg": "request", "trace_id": "demo-exec-1", "method": "POST", "route": "/quotes/{quote_id}/execute", "status": 200, "duration_ms": 4.43}
{"ts": "2026-12-10T15:49:49.725254+00:00", "level": "INFO", "logger": "fx_engine.execute", "msg": "execute replayed", "trace_id": "demo-exec-2", "quote_id": "1ce5fd54-0c63-42c8-96ee-8243e1a1969b"}
{"ts": "2026-12-10T15:49:49.726555+00:00", "level": "INFO", "logger": "fx_engine.api", "msg": "request", "trace_id": "demo-exec-2", "method": "POST", "route": "/quotes/{quote_id}/execute", "status": 200, "duration_ms": 4.38}
```

To find everything about one conversion, grep the logs for the quote's
`trace_id` and for `quote_trace_id`.

## Layout

```
fx_engine/
  money.py         currencies, parsing, deal limits, the ONLY rounding code
  rates.py         RateProvider, open.er-api client, validation, staleness
  quotes.py        quote creation (rate and amounts fixed at creation)
  execute.py       the BEGIN IMMEDIATE execute transaction
  accounts.py      customers, conditional debit, credit
  db.py            schema (CHECK/UNIQUE back up the invariants), connections
  api.py           FastAPI routes, error -> status mapping, refresh loop
  observability.py trace IDs, JSON logs, Prometheus metrics
tests/             pytest suite
scripts/           runnable demos
review/            reproductions for REVIEW.md
planted_bugs/      the provided code under review (unmodified)
```

## Known limitations

- **One SQLite writer.** `BEGIN IMMEDIATE` serialises every execute through
  one lock. That's correct and measured, with p95 around 140 ms at 100
  concurrent requests, but it doesn't scale out horizontally.
- **Idempotency keys are never cleaned up.** They're kept indefinitely; there
  is no retention job.
- **Rates come from one provider** that publishes once a day. Failure means
  we keep quoting on the last good rates within the staleness limit, then
  refuse. There is no automatic failover to a second source.
- **Spreads are config values** I chose (EUR 25 bps, KES/NGN 150 bps), not
  market data.
- **Balances are updated in place.** There's a transactions record per
  execute, but not a full double-entry ledger.
- **No auth,** per the brief. The credit endpoint is a test fixture and would
  not exist in production.
- **One cosmetic test warning:** Starlette's test client asks for `httpx2`.
  It isn't added, because it's outside the agreed dependency list.

## With another day

1. **Postgres:** row locks (`SELECT … FOR UPDATE`) and real parallel writers,
   reusing the same invariant tests against the new backend.
2. **A double-entry ledger table,** so balances become a derived view and
   every movement is auditable.
3. **A second rate provider** with failover, and an alert on
   `fx_rates_stale`.
4. **Idempotency-key expiry,** plus a proper load test (sustained traffic,
   not bursts) to find the point where the single writer saturates.

## Time spent

- **Wall clock:** about 22 hours, from roughly 10 pm to 8 pm the next day,
  including sleep and a full workday.
- **Active engagement:** about 2 hours across two sessions.

The active time went into specifying, deciding and reviewing. Claude Code
wrote the code under the constraints in `CLAUDE.md`. Each step was proposed,
approved, committed and pushed separately, as the git history shows.
`DECISIONS.md` covers who decided what.
