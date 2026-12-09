# CLAUDE.md — instructions for the coding agent

You are implementing the FX engine specified in `SPEC.md`. The human is the
architect: they own decisions, you own execution. `SPEC.md` is the source of
truth — if code and spec disagree, the code is wrong.

## Ground rules

- **Spec gaps or conflicts: stop and ask.** Never resolve an ambiguity
  silently. Once answered, the answer is added to `SPEC.md` in its own commit
  *before* the code that depends on it.
- **Never edit** `ASSIGNMENT.md` or anything under `planted_bugs/`. The review
  of `planted_bugs/` goes in `REVIEW.md`; don't fix that code.
- **Dependencies are an allow-list:** `fastapi`, `uvicorn`, `pydantic`,
  `httpx`, `prometheus-client`, `pytest`, `hypothesis`, `respx`. Anything else
  (including an ORM) needs explicit approval. Use stdlib `sqlite3`.
- **Commits:** one logical change per commit, imperative subject ≤ 72 chars,
  body says *why*. Propose the commit (files + message) and wait for approval
  before running `git commit` / `git push`. The test suite must pass at every
  commit.

## Money rules (non-negotiable)

- `float` never touches money or rates — not in code, tests, JSON, or SQL.
  Parse API amounts from strings straight to `Decimal`; serialise as strings.
- All quantizing and rounding lives in one module (`fx_engine/money.py`).
  Nothing else calls `.quantize()`.
- Balances are integer minor units in the DB; convert only at the boundary.
- Rounding mode is `ROUND_DOWN` per `SPEC.md`. Do not "improve" it.

## Database rules

- Open connections with `isolation_level=None` and manage transactions
  explicitly; execute runs inside `BEGIN IMMEDIATE … COMMIT`.
- Enable WAL and `busy_timeout`. Enforce invariants in the schema too
  (`CHECK (amount >= 0)`, `UNIQUE (customer_id, idempotency_key)`).
- No read-then-write without the lock held: debits are a single conditional
  `UPDATE … WHERE amount >= ?`, quote status changes are `WHERE status = 'OPEN'`.

## Testing rules

- **Invariant tests come first.** For I1–I5 in `SPEC.md`, write the test,
  run it and show it failing, *then* implement. Name tests after the invariant
  (`test_i1_parallel_execute_succeeds_exactly_once`).
- Concurrency tests use real threads against a file-backed SQLite DB, never
  `:memory:`, and never mocks of the locking.
- Property tests (Hypothesis) cover rounding and conversion over random
  amounts and all 12 pairs.
- Never hit the real rates API in tests; use `respx` to mock it.
- Never weaken or delete an existing test to make code pass. If you think a
  test is wrong, say so and ask.

## Code style

- Small modules, type hints, no dead code, no commented-out code, no
  speculative abstractions (the only interface is `RateProvider`).
- Errors are raised as typed domain exceptions and mapped to the
  `SPEC.md` error codes in one place in the API layer.
- Log with structured JSON; every log line carries `trace_id`.

## Layout

```
fx_engine/      app package (api, money, rates, quotes, execute, db, observability)
tests/          pytest suite
scripts/        runnable demos (concurrency, rate failure)
```

## Commands

```
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
pytest -q
uvicorn fx_engine.api:app --reload
```
