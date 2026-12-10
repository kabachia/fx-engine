# FX Engine — Technical Spec

Written before implementation. Where the brief was ambiguous, the assumption
is stated inline and marked **Assumption**.

## Scope

Currencies: **USD, EUR, KES, NGN**. Operations: create customer, credit
balance (test fixture), view balances, create quote, execute quote, refresh
rates, view rates. Stack: Python 3.12, FastAPI, SQLite (WAL mode).

**Out of scope:** auth/authz, fees other than spread, withdrawals, reversals,
partial fills, multi-instance deployment (SQLite = single writer host).

## Money & rounding

| Currency | Minor units |
|---|---|
| USD, EUR, KES, NGN | 2 (ISO 4217) |

- All arithmetic uses `decimal.Decimal`; floats are never used to represent
  money or rates. API amounts are JSON **strings** (`"100.50"`).
- Balances are stored as **integer minor units** so the database can enforce
  `CHECK (balance >= 0)` and do conditional atomic updates.
- Input amounts with more decimal places than the currency's minor units are
  rejected (`400 INVALID_AMOUNT`), never silently rounded. Amount must be > 0.
- **Per-quote deal limit** on the source amount (about USD 1M equivalent):
  USD/EUR 1,000,000.00; KES/NGN 1,000,000,000.00. Above it →
  `400 AMOUNT_TOO_LARGE`. Real desks have deal limits; it also bounds
  integer and Decimal sizes. Limits are config.
- Rates are computed at full precision, then quantized to **12 decimal
  places, `ROUND_DOWN`**, and stored on the quote.
- Payout = `source_amount × quote_rate`, rounded **`ROUND_DOWN`** to the
  destination's minor unit (rounding always favours the house, never the
  customer). Rounding happens exactly once, at the end.
- If the payout rounds to 0 minor units → `422 AMOUNT_TOO_SMALL`.

## Rates, spreads & routing

- Every rate is stored as **mid units of X per 1 USD** (`m_X`, `m_USD = 1`).
- Each currency has a configured **half-spread** `s_X` vs USD:
  USD 0, EUR 25 bps, KES 150 bps, NGN 150 bps (config, not code).
- **Routing rule: every conversion goes through USD.** USD/X and X/USD are
  one leg; every other pair (EUR/KES, KES/NGN, …) is a cross of two legs.
  The customer always gets the side of each leg that is worse for them:

  `rate(F→T) = (m_T / m_F) × (1 − s_F) × (1 − s_T)`

  So on a cross the spreads **compound multiplicatively**, which works out to
  about `s_F + s_T` in total. Example: KES→NGN pays ≈ 300 bps; USD→KES pays
  150 bps. Round-tripping A→B→A always loses money (this is tested).
- Source: `open.er-api.com/v6/latest/USD` (free, no key, USD base), behind a
  `RateProvider` interface so it can be swapped. **Assumption:** this
  replaces exchangeratesapi.io because that service needs a key and its free
  tier is EUR-base only.

## Rate-source failure policy

- Fetch: 3 s timeout, 2 retries with backoff. Runs on a background schedule
  every 10 min, and on `POST /rates/refresh`.
- A response is rejected (keeping the previous rates) if any currency is
  missing, non-positive, or moves > 10% from the last stored value.
  Real currencies do sometimes move that far (NGN, 2023), so an operator can
  accept a rejected move with `POST /rates/refresh?force=true`; this skips
  only the move check (never the payload checks) and is logged at WARNING
  as an override.
- A failed `POST /rates/refresh` returns **`502 RATE_SOURCE_ERROR`** with the
  reason and the `fetched_at` of the rates still in use.
- Two separate staleness checks:
  - `fetched_at` age > **1 h** (we have lost contact), or
  - provider `published_at` age > **26 h** (provider publishes daily)
  → quoting returns **`503 RATES_STALE`**. Below these limits we keep quoting
  on the last good rates. Executing an existing, unexpired quote is unaffected
  (its rate is already locked).
- `/healthz` reports `degraded` when rates are stale; there is no fallback
  to hardcoded rates.

## Quotes

- `POST /quotes {customer_id, from_currency, to_currency, amount}` → `quote_id`
  (UUID4), `rate`, `source_amount`, `target_amount`, `expires_at`,
  `rates_as_of`. `from ≠ to`.
- Valid for **60 s**: `expires_at = created_at + 60s`; expired iff
  `now >= expires_at` (server UTC clock only).
- **Bound to the customer at creation.** Rate and both amounts are fixed at
  creation and never recomputed on execute.
- Balance is **not** checked at quote time (it may change before execute).

## Execute (the core invariants)

`POST /quotes/{id}/execute {customer_id}`, header `Idempotency-Key` **required**.

Inside **one SQLite transaction opened with `BEGIN IMMEDIATE`** (takes the
write lock up front, so concurrent executes queue behind each other):

1. Look up `(customer_id, idempotency_key)`. If found with the same quote →
   return the stored response with `Idempotent-Replayed: true`; with a
   different quote → `409 IDEMPOTENCY_KEY_REUSED`.
2. Load the quote: missing or belonging to another customer →
   `404 QUOTE_NOT_FOUND`; already executed → `409 QUOTE_ALREADY_EXECUTED`;
   expired → `410 QUOTE_EXPIRED`.
3. Debit: `UPDATE balances SET amount = amount - :x WHERE … AND amount >= :x`;
   if no row is updated → `422 INSUFFICIENT_FUNDS`.
4. Credit the destination balance (creating the row if needed).
5. Mark the quote `EXECUTED` (`WHERE status = 'OPEN'`), insert the
   transaction record, store the idempotency response, then `COMMIT`.

Any error or crash before `COMMIT` rolls everything back: **both legs or
neither**. Failed executes are not recorded against the idempotency key, so
a retry after funding the account can succeed.

**Invariants (each covered by a test):**
- I1 A quote executes at most once (N parallel executes → exactly 1 success).
- I2 The same idempotency key never moves money twice.
- I3 No balance is ever negative.
- I4 Debit and credit both happen or neither does, including after an
  injected failure between the two legs.
- I5 Money is not created: for every executed transaction,
  `target = ROUND_DOWN(source × rate)`.

## Errors

JSON body `{"error": {"code", "message", "trace_id"}}`. `400` validation,
`404` not found, `409` conflict, `410` expired, `422` business rule,
`503` rates stale.

## Observability

- Every request gets a trace ID (from the `X-Request-ID` header if supplied,
  otherwise generated); it is echoed in the response and in every log line.
- A quote stores the trace ID it was created under; execute logs that
  `quote_trace_id` next to its own trace ID, linking quote → execute.
- JSON structured logs on stdout. `GET /healthz` (DB + rate freshness),
  `GET /metrics` (Prometheus: quotes, executes by outcome, rate refresh
  failures, rate age).
