"""Concurrency demo: parallel HTTP executes against a multi-process server.

Runs the real app under uvicorn with several worker processes sharing one
SQLite file, so the locking is tested across processes, not just threads.

    python scripts/demo_concurrency.py [--parallel 50] [--workers 4]
"""

import argparse
import statistics
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx
from _harness import Checks, fake_rates_server, fx_server, new_funded_customer, new_quote


def burst(base_url: str, requests: list[tuple[str, dict, dict]]) -> list[tuple[int, dict, float]]:
    """Fire all requests at once; return (status, body, seconds) for each."""

    def send(req):
        path, body, headers = req
        with httpx.Client(base_url=base_url, timeout=30) as c:
            start = time.perf_counter()
            r = c.post(path, json=body, headers=headers)
            return r.status_code, r.json() | {"_replayed": "idempotent-replayed" in r.headers}, \
                time.perf_counter() - start

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(send, requests))


def latency(results) -> str:
    times = sorted(t * 1000 for _, _, t in results)
    p95 = times[max(0, int(len(times) * 0.95) - 1)]
    return f"p50 {statistics.median(times):.0f} ms, p95 {p95:.0f} ms, max {times[-1]:.0f} ms"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--parallel", type=int, default=50)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    n, checks = args.parallel, Checks()

    with fake_rates_server() as rates, fx_server(rates.url, workers=args.workers) as client:
        base = str(client.base_url)
        print(f"server: {args.workers} worker processes, one SQLite file; {n} parallel requests\n")

        print(f"1. I1 - one quote, {n} parallel executes, {n} different idempotency keys")
        customer = new_funded_customer(client, "1000")
        qid = new_quote(client, customer, "100").json()["quote_id"]
        results = burst(base, [(f"/quotes/{qid}/execute", {"customer_id": customer},
                                {"Idempotency-Key": f"key-{i}"}) for i in range(n)])
        statuses = Counter(s for s, _, _ in results)
        print(f"   responses: {dict(statuses)}   {latency(results)}")
        balances = client.get(f"/customers/{customer}/balances").json()["balances"]
        checks.check("exactly one 200", statuses[200] == 1)
        checks.check(f"{n - 1} x 409 QUOTE_ALREADY_EXECUTED", statuses[409] == n - 1)
        checks.check("USD debited once", balances["USD"] == "900.00", balances["USD"])

        print(f"\n2. I2 - one quote, {n} parallel retries with the SAME idempotency key")
        customer = new_funded_customer(client, "1000")
        qid = new_quote(client, customer, "100").json()["quote_id"]
        results = burst(base, [(f"/quotes/{qid}/execute", {"customer_id": customer},
                                {"Idempotency-Key": "same-key"})] * n)
        statuses = Counter(s for s, _, _ in results)
        originals = sum(1 for s, b, _ in results if s == 200 and not b["_replayed"])
        tx_ids = {b.get("transaction_id") for _, b, _ in results}
        print(f"   responses: {dict(statuses)}, executed {originals}, replayed {n - originals}"
              f"   {latency(results)}")
        balances = client.get(f"/customers/{customer}/balances").json()["balances"]
        checks.check(f"all {n} got 200", statuses[200] == n)
        checks.check("exactly one real execution, rest replayed", originals == 1)
        checks.check("every response has the same transaction_id", len(tx_ids) == 1)
        checks.check("USD debited once", balances["USD"] == "900.00", balances["USD"])

        print("\n3. I3 - 10 quotes of 300 USD executed in parallel against 1000 USD")
        customer = new_funded_customer(client, "1000")
        qids = [new_quote(client, customer, "300").json()["quote_id"] for _ in range(10)]
        results = burst(base, [(f"/quotes/{q}/execute", {"customer_id": customer},
                                {"Idempotency-Key": f"k-{q}"}) for q in qids])
        statuses = Counter(s for s, _, _ in results)
        print(f"   responses: {dict(statuses)}   {latency(results)}")
        balances = client.get(f"/customers/{customer}/balances").json()["balances"]
        checks.check("exactly 3 executed", statuses[200] == 3)
        checks.check("7 x 422 INSUFFICIENT_FUNDS", statuses[422] == 7)
        checks.check("balance never negative", balances["USD"] == "100.00", balances["USD"])

        errors = [line for line in client.log_path.read_text().splitlines()
                  if '"level": "ERROR"' in line]
        checks.check("no server errors logged", not errors, f"{len(errors)} errors")

    checks.finish()


if __name__ == "__main__":
    main()
