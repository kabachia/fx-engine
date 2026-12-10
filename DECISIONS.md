# Decisions

How this was built: I acted as architect and reviewer, and Claude Code (Opus)
wrote the code. The agent raised each decision as a question with options and
a recommendation. I chose, and it worked under the rules in `CLAUDE.md`. Every
commit was proposed to me and approved before it was made. About 2 hours of
active time in total.

## Main trade-offs

| Decision | Chosen | Rejected | Why |
|---|---|---|---|
| Stack | FastAPI + SQLite | Postgres; Flask | Reviewers run it with zero setup. SQLite's `BEGIN IMMEDIATE` gives a simple, testable concurrency model. The cost is a single writer (see README limitations). |
| Balances | Integer minor units, `CHECK (>= 0)` | Decimal as text | The database itself refuses an overdraft, and the debit is a single conditional `UPDATE`. |
| Rounding | `ROUND_DOWN` to minor units, once, at the end | `HALF_EVEN`, `HALF_UP` | Rounding never favours the customer, and there's one rule to test. |
| Routing | Everything via USD; crosses compound both spreads | Cheapest of USD/EUR | One deterministic path. A round trip provably loses, so there's no arbitrage. |
| Rate failure | Quote on last good rates, then `503` past 1 h (fetch) / 26 h (publish) | Refuse at once; widen the spread | One API blip shouldn't cause an outage, but we never quote blind. |
| Rate source | open.er-api.com behind a `RateProvider` interface | exchangeratesapi.io | It needs no key and returns a USD base. The one named in the brief needs a key and is EUR-only. |
| Idempotency | Required key, scoped per customer, replay or `409` | Optional key | A client that loses a response must be able to find out what happened. |
| Large rate moves | Reject over 10%, with an operator `force=true` override | Reject only; accept and flag | Bad data is never priced automatically, and a real devaluation is one logged action away from being accepted. |
| Deal limit | About USD 1M equivalent per quote | No cap | Real desks have limits, and it bounds the size of Decimal numbers. |

## What I decided vs. what I delegated

**I decided:**
- everything in the table above
- the agent's operating rules: invariant tests first, a fixed dependency allow-list, approval before every commit, stop and ask on spec gaps
- committing the red tests as strict `xfail` so the tests-first order shows in the history
- the severity order in `REVIEW.md`

Except for the last one, I chose the agent's recommended option. I'm stating
that plainly rather than presenting those choices as my own designs.

**I overrode one recommendation.** The agent ranked cross-pair mispricing as
review blocker #1. I put the **double-execution race first**. The mispricing
is bigger per trade, but only on KES/NGN pairs. The race hits every pair and
fires on ordinary client behaviour: double-taps, timeouts and retries. It's
the defect the brief's I1 requirement exists for, and the one a reviewer
signing off a payments PR should stop on first.

**I delegated:**
- all of the code and tests
- the schema and the demo design
- the specific spread figures (placeholders, not market data)
- smaller semantic calls the agent flagged for my review rather than asking about:
  - a quote belonging to another customer returns `404`, not `403`
  - a failed execute doesn't use up its idempotency key
  - `rates_as_of` is the provider's publish time
  - `synchronous=FULL`

## One thing the AI got wrong, and how it was caught

**It fixed one instance of a bug without looking for the others.** An early
live smoke test showed that the background rate refresh died silently. It had
opened a SQLite connection on one thread and used it on another. The agent
fixed that loop and added tests, but it didn't ask where else the code did
the same thing.

The same bug was in the per-request database dependency. FastAPI can run a
dependency's setup, the endpoint and the cleanup on different worker threads.
All 130-odd tests passed, because the test client sends requests one at a
time and threads happened to be reused. **It was caught by the concurrency
demo** I required as runnable evidence. That demo fires parallel HTTP requests
at 4 server processes, and **38 of 50 requests returned 500.** Balances stayed
correct throughout: the transaction and schema constraints held. But valid
requests were failing under exactly the load the brief asks us to prove.

The fix was one line (`check_same_thread=False`, safe because each connection
belongs to one request at a time). It came with a regression test that sends
parallel requests through the API, which failed 3/3 before the fix.

**Lesson:** when an AI fixes a bug, ask where else that pattern exists. And
unit tests that run sequentially can't prove concurrency claims; only
end-to-end evidence under real parallel load can.

## What I didn't trust without verifying

- **Green concurrency tests.** Each was checked against deliberately broken
  code: a zero lock timeout, a deferred `BEGIN`, a missing debit guard, a
  missing idempotency lookup. A test that passes on broken code proves
  nothing. These checks also showed that the schema's `CHECK`/`UNIQUE`
  constraints stop money from moving even when the application guard is
  removed.
- **"Tests first."** The execute tests were run and seen failing on a stub,
  for the right reason, before any implementation existed.
- **Smoke-test passes.** The first "passing" live run turned out to be served
  by a stale server process from an earlier run. It was discarded and rerun
  with a check of which process owned the port.
- **Review findings.** False positives cost points, so nothing went into
  `REVIEW.md` unreproduced. One suspected bug (float drift) didn't show up at
  realistic amounts, and was downgraded from major to minor on the evidence.
  A race reproduction that only caught the bug in about 2 runs out of 3 was
  made deterministic before it counted as evidence.
- **Decimal reference values.** A property test's "expected" value turned out
  to use Python's default 28-digit precision. It was the same flaw the code
  was guarding against, so the test could have agreed with a wrong answer.
  References now use exact `Fraction` arithmetic.
- **Numbers in the docs.** The README's log sample was checked line by line
  against real output. One hand-copied duration was wrong, and was fixed.

The verification itself was mostly done by the agent. My part was writing
those requirements into `CLAUDE.md` and the commit gate, and reading the
evidence before approving each step.
