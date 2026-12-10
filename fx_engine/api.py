"""HTTP API. Maps domain errors to SPEC.md status codes; owns trace IDs, metrics and the refresh loop."""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from itertools import permutations

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from fx_engine import accounts
from fx_engine.config import Settings
from fx_engine.db import connect, init_schema
from fx_engine.errors import DomainError, RateSourceError
from fx_engine.execute import execute_quote
from fx_engine.money import Currency, format_amount, parse_amount, parse_currency
from fx_engine.observability import Metrics, configure_logging, resolve_trace_id, trace_id_var
from fx_engine.quotes import Quote, create_quote
from fx_engine.rates import OpenErApiProvider, RateProvider, load_rates, refresh_rates, staleness_reason

log = logging.getLogger(__name__)

STATUS_BY_CODE = {
    "INVALID_AMOUNT": 400,
    "AMOUNT_TOO_LARGE": 400,
    "UNSUPPORTED_CURRENCY": 400,
    "SAME_CURRENCY": 400,
    "MISSING_IDEMPOTENCY_KEY": 400,
    "VALIDATION_ERROR": 400,
    "CUSTOMER_NOT_FOUND": 404,
    "QUOTE_NOT_FOUND": 404,
    "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405,
    "QUOTE_ALREADY_EXECUTED": 409,
    "IDEMPOTENCY_KEY_REUSED": 409,
    "QUOTE_EXPIRED": 410,
    "INSUFFICIENT_FUNDS": 422,
    "AMOUNT_TOO_SMALL": 422,
    "RATE_SOURCE_ERROR": 502,
    "RATES_STALE": 503,
}


# --- request bodies: amounts are strings; numbers are rejected, never coerced ---

class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CreditBody(_Body):
    currency: str
    amount: str


class QuoteBody(_Body):
    customer_id: str
    from_currency: str
    to_currency: str
    amount: str


class ExecuteBody(_Body):
    customer_id: str


def _error(code: str, message: str, **details: object) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "trace_id": trace_id_var.get(), **details}}
    return JSONResponse(body, status_code=STATUS_BY_CODE.get(code, 500))


def _quote_json(q: Quote) -> dict:
    return {
        "quote_id": q.id,
        "customer_id": q.customer_id,
        "from_currency": q.from_currency.value,
        "to_currency": q.to_currency.value,
        "source_amount": format_amount(q.source_amount, q.from_currency),
        "target_amount": format_amount(q.target_amount, q.to_currency),
        "rate": str(q.rate),
        "rates_as_of": q.rates_as_of.isoformat(),
        "created_at": q.created_at.isoformat(),
        "expires_at": q.expires_at.isoformat(),
    }


def create_app(
    settings: Settings | None = None,
    provider: RateProvider | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    run_refresh_loop: bool = True,
) -> FastAPI:
    settings = settings or Settings.from_env()
    provider = provider or OpenErApiProvider(
        settings.rates_url, settings.fetch_timeout_s, settings.fetch_retries
    )
    metrics = Metrics()

    def refresh(conn: sqlite3.Connection, force: bool = False):
        try:
            snapshot = refresh_rates(conn, provider, settings, clock(), force=force)
        except RateSourceError:
            metrics.refreshes.labels("failure").inc()
            raise
        metrics.refreshes.labels("forced" if force else "success").inc()
        log.info("rates refreshed", extra={"published_at": snapshot.published_at, "forced": force})
        return snapshot

    def scheduled_refresh() -> None:
        # Runs in a worker thread, so it opens its own connection there:
        # sqlite3 connections may not cross threads.
        conn = connect(settings.db_path)
        try:
            refresh(conn)
        finally:
            conn.close()

    async def refresh_loop() -> None:
        while True:
            trace_id_var.set(resolve_trace_id(None))
            try:
                await asyncio.to_thread(scheduled_refresh)
            except RateSourceError as exc:
                log.error("scheduled rate refresh failed", extra={"reason": exc.message})
            except Exception:
                # The loop must outlive any bug in one iteration, or rates
                # silently go stale and quoting stops an hour later.
                log.exception("scheduled rate refresh crashed")
            await asyncio.sleep(settings.refresh_interval.total_seconds())

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        conn = connect(settings.db_path)
        init_schema(conn)
        conn.close()
        task = asyncio.create_task(refresh_loop()) if run_refresh_loop else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="FX Engine", lifespan=lifespan)

    def db() -> Iterator[sqlite3.Connection]:
        conn = connect(settings.db_path)
        try:
            yield conn
        finally:
            conn.close()

    # --- cross-cutting -----------------------------------------------------

    @app.middleware("http")
    async def trace_and_measure(request: Request, call_next):
        trace_id = resolve_trace_id(request.headers.get("X-Request-ID"))
        token = trace_id_var.set(trace_id)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # Handled here, not by an app-level handler: Starlette runs those
            # outside this middleware, after the trace ID has been reset.
            log.exception("unhandled error", extra={"trace_id": trace_id})
            response = _error("INTERNAL_ERROR", "internal error")
        finally:
            trace_id_var.reset(token)
        elapsed = time.perf_counter() - start
        route = request.scope.get("route")
        route_path = getattr(route, "path", "unmatched")
        metrics.requests.labels(request.method, route_path, response.status_code).observe(elapsed)
        log.info("request", extra={
            "trace_id": trace_id, "method": request.method, "route": route_path,
            "status": response.status_code, "duration_ms": round(elapsed * 1000, 2),
        })
        response.headers["X-Request-ID"] = trace_id
        return response

    @app.exception_handler(DomainError)
    async def domain_error(_: Request, exc: DomainError):
        return _error(exc.code, exc.message, **exc.details)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException):
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(exc.status_code, "HTTP_ERROR")
        response = _error(code, str(exc.detail))
        response.status_code = exc.status_code
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        return _error("VALIDATION_ERROR", "; ".join(problems))

    # --- customers -----------------------------------------------------------

    def balances_json(conn: sqlite3.Connection, customer_id: str) -> dict:
        balances = accounts.get_balances(conn, customer_id)
        return {"customer_id": customer_id,
                "balances": {c.value: format_amount(a, c) for c, a in balances.items()}}

    @app.post("/customers", status_code=201)
    def create_customer(conn: sqlite3.Connection = Depends(db)):
        return {"customer_id": accounts.create_customer(conn)}

    @app.get("/customers/{customer_id}/balances")
    def get_balances(customer_id: str, conn: sqlite3.Connection = Depends(db)):
        return balances_json(conn, customer_id)

    @app.post("/customers/{customer_id}/credit")
    def credit(customer_id: str, body: CreditBody, conn: sqlite3.Connection = Depends(db)):
        """Test fixture. Same per-call cap as a quote (the deal limit)."""
        currency = parse_currency(body.currency)
        accounts.credit_customer(conn, customer_id, currency, parse_amount(body.amount, currency))
        return balances_json(conn, customer_id)

    # --- quotes --------------------------------------------------------------

    @app.post("/quotes", status_code=201)
    def post_quote(body: QuoteBody, conn: sqlite3.Connection = Depends(db)):
        quote = create_quote(
            conn, settings, customer_id=body.customer_id, from_currency=body.from_currency,
            to_currency=body.to_currency, amount=body.amount, now=clock(),
            trace_id=trace_id_var.get(),
        )
        metrics.quotes.labels(f"{quote.from_currency}/{quote.to_currency}").inc()
        log.info("quote created", extra={
            "quote_id": quote.id, "pair": f"{quote.from_currency}/{quote.to_currency}",
            "source_amount": str(quote.source_amount), "rate": str(quote.rate),
        })
        return _quote_json(quote)

    @app.post("/quotes/{quote_id}/execute")
    def post_execute(
        quote_id: str,
        body: ExecuteBody,
        idempotency_key: str = Header(default=""),
        conn: sqlite3.Connection = Depends(db),
    ):
        try:
            result = execute_quote(
                conn, quote_id=quote_id, customer_id=body.customer_id,
                idempotency_key=idempotency_key, now=clock(), trace_id=trace_id_var.get(),
            )
        except DomainError as exc:
            metrics.executes.labels(exc.code).inc()
            log.info("execute rejected", extra={"quote_id": quote_id, "code": exc.code})
            raise
        metrics.executes.labels("replayed" if result.replayed else "executed").inc()
        headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
        return JSONResponse(result.body, headers=headers)

    # --- rates ---------------------------------------------------------------

    def rates_json(conn: sqlite3.Connection) -> dict:
        snapshot = load_rates(conn)
        stale = staleness_reason(snapshot, settings, clock())
        if snapshot is None:
            return {"stale": stale}
        return {
            "base": "USD",
            "source": snapshot.source,
            "fetched_at": snapshot.fetched_at.isoformat(),
            "published_at": snapshot.published_at.isoformat(),
            "stale": stale,
            "mid": {c.value: str(m) for c, m in snapshot.mids.items()},
            "quoted": {
                f"{f}/{t}": str(snapshot.rate(f, t, settings.spreads_bps))
                for f, t in permutations(Currency, 2)
            },
        }

    @app.post("/rates/refresh")
    def post_refresh(force: bool = False, conn: sqlite3.Connection = Depends(db)):
        try:
            refresh(conn, force=force)
        except RateSourceError as exc:
            previous = load_rates(conn)
            raise RateSourceError(
                exc.message,
                rates_fetched_at=previous.fetched_at.isoformat() if previous else None,
            ) from exc
        return rates_json(conn)

    @app.get("/rates")
    def get_rates(conn: sqlite3.Connection = Depends(db)):
        return rates_json(conn)

    # --- operations ------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        try:
            conn = connect(settings.db_path)
            try:
                conn.execute("SELECT 1").fetchone()
                snapshot = load_rates(conn)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return JSONResponse({"status": "down", "db": repr(exc)}, status_code=503)
        stale = staleness_reason(snapshot, settings, clock())
        return {
            "status": "degraded" if stale else "ok",
            "db": "ok",
            "rates": {
                "stale": stale,
                "fetched_at": snapshot.fetched_at.isoformat() if snapshot else None,
                "published_at": snapshot.published_at.isoformat() if snapshot else None,
            },
        }

    @app.get("/metrics")
    def get_metrics(conn: sqlite3.Connection = Depends(db)):
        now = clock()
        snapshot = load_rates(conn)
        if snapshot is not None:
            metrics.rate_age.labels("fetched").set((now - snapshot.fetched_at).total_seconds())
            metrics.rate_age.labels("published").set((now - snapshot.published_at).total_seconds())
        metrics.rates_stale.set(1 if staleness_reason(snapshot, settings, now) else 0)
        return PlainTextResponse(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    return app


def main() -> FastAPI:
    """uvicorn entry point: `uvicorn --factory fx_engine.api:main`."""
    configure_logging()
    return create_app()
