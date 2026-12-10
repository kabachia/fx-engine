# Review: `planted_bugs/` FX engine

**Verdict: request changes. Do not merge.** Four blockers. Concurrent
executes of one quote all succeed, so any retry or double-tap double-spends.
Cross pairs are mispriced by four orders of magnitude, and every direct trade
has the spread pointing the wrong way, so a customer can loop USD→KES→USD for a
risk-free +0.5%. And execute ignores the price the customer was quoted.

Every finding below is **reproduced**, not inferred, except where marked *by
inspection*. Run the reproductions yourself (they pass while the bugs exist;
the planted code is imported unmodified, only its DB path is redirected):

```bash
pytest review/ -v
```

Spec references (`I1`–`I5`, sections) point to this repo's [`SPEC.md`](SPEC.md).

## Summary

| # | Severity | Issue | Where |
|---|---|---|---|
| 1 | **Blocker** | Concurrent executes of one quote all succeed | `fx.py:121-139` |
| 2 | **Blocker** | Cross pairs (KES↔NGN) priced ~17,000× too high | `fx.py:193-200` |
| 3 | **Blocker** | Spread favours the customer → risk-free arbitrage | `fx.py:185-190` |
| 4 | **Blocker** | Execute re-prices at the current rate, not the quoted one | `fx.py:126-132` |
| 5 | Major | Idempotency key not bound to the request; races return 500 | `fx.py:102-110, 172-177` |
| 6 | Major | Rates never refresh, yet report themselves fresh | `rates.py:36-40` |
| 7 | Minor | Float arithmetic in the quote path (drifts above ~10M USD) | `fx.py:60-63` |
| 8 | Minor | Error semantics: every failure is 400; bad input is 500 | `app.py:46-55, 71` |
| 9 | Minor | Correlation ID generated but never logged or returned | `app.py:27-39` |
| 10 | Minor | `debug=True` on the documented run command | `app.py:95` |
| 11 | Nit | Quote executable at exactly `expires_at` | `fx.py:121` |

---

## 1. Blocker: concurrent executes of one quote all succeed (double spend)

**What's wrong.** `execute_quote` reads `executed` (line 123), then later
`UPDATE quotes SET executed = 1 WHERE id = ?` (line 136) with no
`AND executed = 0` guard. The read runs outside any transaction (Python's
sqlite3 only opens one before the first DML), so nothing stops two requests
from both reading `0`. `_execute_lock` (line 21) doesn't help: it is a
`threading.Lock`, so it's per-process, and it is taken *after* the check, so it
only serialises the writes, not the decision.

**Production impact.** With 20 parallel requests for one quote, **all 20
succeeded and wrote 20 transaction rows** in 2 of 3 plain trials. The
reproduction makes it deterministic by pausing both requests inside the check
window. Double-taps, client retries and load-balancer retries all produce this.
With balances implemented, each duplicate is a real second conversion. Under
gunicorn with several workers the lock is meaningless. Violates **I1**.

**Fix.** One transaction from check to commit, opened with `BEGIN IMMEDIATE`
(SQLite) or `SELECT … FOR UPDATE` (Postgres), *and* a conditional
`UPDATE … WHERE id = ? AND executed = 0` whose rowcount must be 1. Delete
`_execute_lock`. Test with N threads against a file-backed DB and assert
exactly one success.

## 2. Blocker: cross pairs priced ~17,000× too high

**What's wrong.** For pairs with no direct or inverse quote, `_effective_rate`
routes through USD by picking `rates.get(f"{from}/USD") or rates.get(f"USD/{from}")`
and multiplying the two legs' `sell`. Only `USD/KES` and `USD/NGN` exist, so for
KES→NGN the first leg is *KES per USD* when it needs to be *USD per KES*. The
leg is never inverted. Result: **KES→NGN = 193,581 NGN per KES; the fair mid is
≈ 11.43.** NGN→KES gives the *same* 193,581, which shows the direction is ignored
entirely.

**Production impact.** Every KES↔NGN conversion pays out ~17,000× fair value.
1,000 KES (≈ 7.7 USD) is quoted 193.6M NGN (≈ 130k USD). One request drains
treasury. These are two of the eight pairs the brief names explicitly. Violates
*Rates, spreads & routing* and I5.

**Fix.** Normalise every rate to one base (mid units per USD) and derive the
cross by division: `rate(F→T) = m_T / m_F`, then apply each leg's spread
against the customer. Add a property test that `rate(A→B) × rate(B→A) < 1`
for all pairs, which catches this bug and #3.

## 3. Blocker: spread points the wrong way, enabling risk-free arbitrage

**What's wrong.** On a direct pair the customer gets `sell = mid × 1.005`, which
is *more* of the target currency than mid, so the house pays the spread rather
than earning it. On an inverse pair it uses `1 / mid` with **no spread at all**.
Combined: USD→KES→USD returns **+0.5% per round trip** (1,000 → 1,005.00 →
1,010.02 → 1,015.08 in the reproduction).

**Production impact.** Every direct trade loses 50 bps. Every inverse trade
earns zero. Anyone who notices can script the loop and compound it without
limit. This isn't rare-edge-case exposure: it's the price on the main path.
Violates *Rates, spreads & routing* ("the customer always gets the side worse
for them").

**Fix.** Same fix as #2. Quote `mid × (1 − s)` in the customer's receiving
direction on every leg, and keep the round-trip property test as a regression
guard.

## 4. Blocker: execute ignores the quoted rate

**What's wrong.** Execute calls `_effective_rate()` again (line 126) and
recomputes `final_amount` from the *current* rate. The stored `rate` and
`final_amount` are never read.

**Production impact.** A quote is a price guarantee for 60 seconds; this makes
it decorative. In the reproduction, the customer was quoted 13,014.75 KES and
received 10,000.00 after a rate change. It hides today only because
`refresh()` is a stub (#6). The moment real rates flow in, every execute
settles at a different price than the customer accepted. That's a
customer-trust and conduct problem, and it re-exposes the house to the market
moves the quote was meant to absorb. Violates *Quotes* ("rate and both amounts
fixed at creation, never recomputed") and I5.

**Fix.** Execute must settle exactly the stored `rate` and amounts, and never
call the rate provider.

## 5. Major: idempotency key is not bound to the request

**What's wrong.**
- The stored key maps only to a response. It isn't scoped to a customer or
  tied to a quote, so a reused key on a *different* quote returns the first
  quote's receipt.
- The lookup (lines 102-110) runs in its own connection, separate from the
  execute transaction, so it isn't atomic with the write.
- The key is optional.

**Production impact.**
- **False success:** key reused on quote B returns quote A's receipt with
  HTTP 200, and **B is never executed**. The client believes it converted.
  Key collisions are realistic: client bugs, or a key derived from something
  like a cart ID.
- **Retries become errors:** 10 parallel retries with the same key gave 1
  success and **9 `IntegrityError`s, i.e. HTTP 500s**. Money was safe, because
  the PK made SQLite roll the duplicates back, but a client that retries on
  500 just loops.
- **No key, no answer:** a client whose response was lost and who retries
  without a key gets "quote already executed" (400). It can't tell whether
  *its* request succeeded. The natural recovery is "re-quote and execute",
  which is a duplicate conversion.

Violates **I2**.

**Fix.** Make the key required. Store `(customer_id, key) → (quote_id,
response)`. Check and write it inside the same transaction as the execute. On a
hit with a matching quote, replay the response; on a hit with a different
quote, return 409.

## 6. Major: rates never refresh, yet report themselves fresh

**What's wrong.** `refresh()` re-applies hard-coded seed rates and then sets
`_last_updated = now`. `POST /rates/refresh` returns `{"status": "ok",
"updated_at": <now>}`. Rates live in process memory, so each worker has its
own copy.

**Production impact.** Prices never move from the seed while every signal
(the refresh endpoint, the timestamp) says they're current. Monitoring keyed
on `updated_at` stays green forever. NGN moved ~40% in a day in 2023; this
engine would keep quoting the stale rate, and with #3 the stale rate is
already wrong in the customer's favour. There's no staleness policy or
failure handling, both required by the brief. *Partly by inspection: the stub
is declared in a comment. The misleading timestamp is reproduced.* Violates
*Rate-source failure policy*.

**Fix.** Fetch a real source with a timeout and retries, and validate the
payload. Record the provider's publish time separately from our fetch time.
Refuse quotes past a staleness limit (503) and surface it in `/healthz`.
Store rates in the DB so all workers agree.

## 7. Minor: float arithmetic in the quote path

**What's wrong.** `generate_quote` computes `float(amount) * float(rate)` and
rounds the result with `ROUND_HALF_UP`. Execute redoes the calculation in
`Decimal`, also `HALF_UP`.

**Production impact.**
- **Ordinary sizes are fine:** there was no drift in 1,000 random amounts
  below 10M USD.
- **Large amounts drift:** quote and execute disagree on **67/1000** amounts
  between 10M and 10B USD, and **983/1000** above that (worst 3.15 NGN).
- **Why it still matters:** there is no amount cap, so nothing prevents those
  sizes.

It's ranked minor because realistic amounts are unaffected. It is still a
direct breach of the brief's *"Decimal precision throughout"*.

On rounding: `HALF_UP` is a valid declared choice, but on a payout it rounds
in the customer's favour about half the time. This repo's spec uses
`ROUND_DOWN`.

**Fix.** Use `Decimal` only, with an explicit context; floats never touch
money. Add a per-currency deal limit.

## 8. Minor: error semantics

**What's wrong.**
- Every engine `ValueError` maps to 400: not found, expired, already
  executed, unknown currency.
- `amount: "NaN"` or `"Infinity"` raises `InvalidOperation`, which isn't a
  `ValueError`, so it escapes to the 500 handler (reproduced).
- A non-string currency (`"from_currency": 1`) raises `AttributeError` on
  `.upper()`, also a 500 (*by inspection*).
- Amounts with sub-cent precision (`"0.001"`) are accepted.

**Production impact.**
- Clients can't tell "re-quote" (expired) apart from "stop, it's done"
  (already executed) without parsing message strings.
- Malformed input pages on-call as server errors.

**Fix.**
- Typed domain errors mapped to distinct statuses: 404, 409, 410, 422.
- Validate amounts as finite, positive decimal strings with at most the
  currency's minor units.

## 9. Minor: correlation ID is generated but unused

**What's wrong.** `X-Request-Id` is read into `request.environ` but only
appears on the 500 path. It isn't in normal log lines, isn't returned in a
header, and isn't stored on the quote.

**Production impact.** You can't trace a customer's quote to its execute, or
join a client report to server logs. The brief requires that linkage. *By
inspection.*

**Fix.** Put the trace ID in a context variable that a log formatter adds to
every line. Echo it in a response header. Store the quote's trace ID and log
it on execute.

## 10. Minor: `debug=True` on the documented run command

`app.run(debug=True)` enables the Werkzeug interactive debugger. It's
PIN-protected, but it is a remote code-execution surface if the port is ever
exposed, and the README tells people to start the app this way. *By
inspection.*

**Fix.** Default to `debug=False`, or read it from an environment flag. Use a
real WSGI server outside development.

## 11. Nit: expiry boundary

`if expires_at < now` lets a quote execute at exactly `expires_at`. That's one
tick of extra exposure. Use `now >= expires_at`, or define the boundary
explicitly in the spec.

---

## Scope gaps (not bugs in what was written, but block sign-off)

- **No customers or balances.** Execute writes a ledger row but debits and
  credits nothing, so the required atomic two-leg execution (I3, I4) isn't
  implemented, and none of the money findings above can be fully assessed.
- **Quotes aren't bound to a customer**, so anyone holding a quote ID can
  execute it.

## Why the suite passes

The tests check shapes, not values:
- `test_inverse_pair_calculation` asserts only `rate > 0`.
- No test exercises a cross pair (#2).
- No test checks a round trip (#3).
- Nothing runs concurrently (#1, #5).
- Rates never change during a test (#4).

Two tests mock the provider, so they assert the call pattern rather than the
price.

## Considered and deliberately not flagged

- **Inline `import json`, `Optional`/`Dict` typing, `from __future__`:**
  style only.
- **`SPREAD_BPS = Decimal("0.005")`:** the name says bps and the value is a
  fraction (50 bps). It's misleading, but the maths is consistent, and the
  real problem is the direction of use (#3).
- **Tests delete the dev `fx.db`:** a test-hygiene annoyance with no
  production impact.
- **Seed `EUR/USD = 1.087` vs `USD/EUR = 0.92`:** checked. They're mutually
  consistent (1/0.92 ≈ 1.0870), so this isn't a bug.

## How this review was done

- **First pass:** I read the code by hand and made a list of suspects.
- **Reproduction:** Claude Code wrote a reproduction script for each suspect,
  run against the unmodified modules. I only kept findings it could
  reproduce.
- **Severity was set by the evidence.** The float issue (#7) was first ranked
  major. It came down to minor once measurement showed it only appears above
  ~10M USD.
- **The race test was made deterministic** after it turned out to fail about
  1 run in 3, so the evidence doesn't depend on timing.
- **Unverified claims are marked:** findings without a reproduction say *by
  inspection*.
