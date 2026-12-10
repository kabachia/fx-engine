"""Shared demo plumbing: a controllable fake rates API and a real uvicorn server.

The fake speaks the open.er-api.com format, so the app's real provider,
retry and validation code is exercised; only the network endpoint is local.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_RATES = {"USD": 1, "EUR": 0.9213, "KES": 129.15, "NGN": 1545.32}


class FakeRates:
    """Modes: ok | down (HTTP 500) | slow (sleeps past the timeout) | garbage."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.rates = dict(BASE_RATES)
        self.slow_seconds = 2.0
        self.requests = 0

    def body(self) -> bytes:
        return json.dumps({
            "result": "success",
            "base_code": "USD",
            "time_last_update_unix": int(time.time()) - 3600,
            "rates": self.rates,
        }).encode()


@contextmanager
def fake_rates_server():
    state = FakeRates()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (stdlib naming)
            state.requests += 1
            if state.mode == "slow":
                time.sleep(state.slow_seconds)
            if state.mode == "down":
                self.send_response(500)
                self.end_headers()
                return
            payload = b'{"result":"error"}' if state.mode == "garbage" else state.body()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass  # "slow" mode: the app timed out and hung up, as intended

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}/v6/latest/USD"
    try:
        yield state
    finally:
        server.shutdown()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def fx_server(rates_url: str, workers: int = 1, **env_overrides: str):
    """Start the real app in a subprocess on a fresh DB; yield an httpx client for it."""
    port = _free_port()
    with tempfile.TemporaryDirectory() as tmp:
        log_path = Path(tmp) / "server.log"
        env = {
            **os.environ,
            "FX_DB_PATH": str(Path(tmp) / "fx.db"),
            "FX_RATES_URL": rates_url,
            **env_overrides,
        }
        with open(log_path, "w") as log_file:
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "--factory", "fx_engine.api:main",
                 "--port", str(port), "--workers", str(workers), "--log-level", "warning"],
                cwd=REPO_ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT,
            )
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)
        try:
            _wait_healthy(client, proc, log_path)
            client.log_path = log_path
            yield client
        finally:
            client.close()
            proc.terminate()
            proc.wait(timeout=10)


def _wait_healthy(client: httpx.Client, proc: subprocess.Popen, log_path: Path) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"server exited early:\n{log_path.read_text()}")
        try:
            if client.get("/healthz").json().get("status") == "ok":
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise SystemExit(f"server never became healthy:\n{log_path.read_text()}")


def new_funded_customer(client: httpx.Client, usd: str) -> str:
    customer = client.post("/customers").json()["customer_id"]
    client.post(f"/customers/{customer}/credit", json={"currency": "USD", "amount": usd})
    return customer


def new_quote(client: httpx.Client, customer: str, amount: str, frm="USD", to="KES") -> httpx.Response:
    return client.post("/quotes", json={
        "customer_id": customer, "from_currency": frm, "to_currency": to, "amount": amount,
    })


class Checks:
    """Collects PASS/FAIL lines; the script's exit code reflects them."""

    def __init__(self) -> None:
        self.failed = 0

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        self.failed += not ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))

    def finish(self) -> None:
        print(f"\n{'ALL CHECKS PASSED' if not self.failed else f'{self.failed} CHECK(S) FAILED'}")
        raise SystemExit(1 if self.failed else 0)
