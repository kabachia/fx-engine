"""Rate-source failure demo: what the API does when the rates provider misbehaves.

Walks through SPEC.md "Rate-source failure policy" against a real server and a
fake provider we can break on purpose. The staleness limit is shortened to a
few seconds (FX_MAX_FETCH_AGE_S) so the demo does not take an hour.

    python scripts/demo_rate_failure.py
"""

import time

from _harness import Checks, fake_rates_server, fx_server, new_funded_customer, new_quote

MAX_FETCH_AGE_S = 4
FETCH_TIMEOUT_S = 1


def show(label: str, response) -> dict:
    body = response.json()
    summary = body.get("error", {}).get("code") or body.get("status") or "ok"
    print(f"   {label:<38} -> {response.status_code} {summary}")
    return body


def main() -> None:
    checks = Checks()
    with fake_rates_server() as rates, fx_server(
        rates.url,
        FX_MAX_FETCH_AGE_S=str(MAX_FETCH_AGE_S),
        FX_FETCH_TIMEOUT_S=str(FETCH_TIMEOUT_S),
        FX_REFRESH_INTERVAL_S="3600",  # no background refresh during the demo
    ) as client:
        customer = new_funded_customer(client, "1000")
        print(f"limits for this demo: fetch timeout {FETCH_TIMEOUT_S}s (+2 retries), "
              f"max fetch age {MAX_FETCH_AGE_S}s\n")

        print("1. Healthy provider")
        show("GET /healthz", client.get("/healthz"))
        checks.check("quoting works", new_quote(client, customer, "100").status_code == 201)

        print("\n2. Provider DOWN (HTTP 500 on every call)")
        rates.mode, before = "down", rates.requests
        body = show("POST /rates/refresh", r := client.post("/rates/refresh"))
        checks.check("refresh fails with 502 RATE_SOURCE_ERROR", r.status_code == 502)
        checks.check("error says which rates are still in use",
                     body["error"].get("rates_fetched_at") is not None,
                     body["error"].get("rates_fetched_at"))
        checks.check("provider was tried 3 times (1 + 2 retries)", rates.requests - before == 3)
        r = new_quote(client, customer, "100")
        show("POST /quotes (last good rates)", r)
        checks.check("still quoting on last good rates, within the age limit", r.status_code == 201)

        print("\n3. Provider SLOW (responds after the timeout)")
        rates.mode, rates.slow_seconds = "slow", FETCH_TIMEOUT_S + 1
        start = time.monotonic()
        show("POST /rates/refresh", r := client.post("/rates/refresh"))
        elapsed = time.monotonic() - start
        checks.check("refresh gives up with 502 instead of hanging", r.status_code == 502,
                     f"{elapsed:.1f}s for 3 timed-out attempts")

        print("\n4. Provider returns GARBAGE (error payload)")
        rates.mode = "garbage"
        body = show("POST /rates/refresh", r := client.post("/rates/refresh"))
        checks.check("bad payload rejected, old rates kept", r.status_code == 502,
                     body["error"]["message"])

        print(f"\n5. Outage outlasts the {MAX_FETCH_AGE_S}s staleness limit")
        rates.mode = "down"
        time.sleep(MAX_FETCH_AGE_S + 0.5)
        quote = new_quote(client, customer, "100")
        show("POST /quotes", quote)
        health = show("GET /healthz", client.get("/healthz"))
        checks.check("quoting refused with 503 RATES_STALE", quote.status_code == 503)
        checks.check("/healthz reports degraded", health["status"] == "degraded",
                     health["rates"]["stale"])
        metrics = client.get("/metrics").text
        checks.check("/metrics exposes fx_rates_stale 1", "fx_rates_stale 1.0" in metrics)

        print("\n6. Provider recovers")
        rates.mode = "ok"
        show("POST /rates/refresh", r := client.post("/rates/refresh"))
        quote = new_quote(client, customer, "100")
        show("POST /quotes", quote)
        checks.check("quoting resumes after a good refresh", quote.status_code == 201)

        print("\n7. Implausible move: NGN +40% in one fetch (e.g. a devaluation, or bad data)")
        rates.rates["NGN"] = round(rates.rates["NGN"] * 1.4, 2)
        body = show("POST /rates/refresh", r := client.post("/rates/refresh"))
        checks.check("move > 10% rejected pending review", r.status_code == 502,
                     body["error"]["message"])
        body = show("POST /rates/refresh?force=true", r := client.post("/rates/refresh?force=true"))
        checks.check("operator override accepts it", r.status_code == 200,
                     f"NGN mid now {body['mid']['NGN']}")
        overrides = [line for line in client.log_path.read_text().splitlines()
                     if "overridden by operator" in line]
        checks.check("override logged at WARNING", any('"WARNING"' in l for l in overrides))

    checks.finish()


if __name__ == "__main__":
    main()
