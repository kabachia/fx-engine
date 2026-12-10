"""Trace IDs, JSON logs and Prometheus metrics (SPEC.md "Observability")."""

import json
import logging
import re
import sys
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

trace_id_var: ContextVar[str] = ContextVar("trace_id", default="-")

_VALID_TRACE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def resolve_trace_id(header_value: str | None) -> str:
    """Use the caller's X-Request-ID if it is safe to log, otherwise mint one."""
    if header_value and _VALID_TRACE_ID.match(header_value):
        return header_value
    return uuid.uuid4().hex


# Attributes every LogRecord has; anything else was passed via `extra=`.
_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "trace_id": getattr(record, "trace_id", None) or trace_id_var.get(),
        }
        entry.update(
            {k: v for k, v in vars(record).items() if k not in _STANDARD_ATTRS and k != "trace_id"}
        )
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("uvicorn.access").disabled = True  # we log requests ourselves


class Metrics:
    """One registry per app instance, so tests can build apps without name clashes."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Histogram(
            "fx_http_request_duration_seconds", "HTTP request latency",
            ["method", "route", "status"], registry=self.registry,
        )
        self.quotes = Counter(
            "fx_quotes_created_total", "Quotes created", ["pair"], registry=self.registry,
        )
        self.executes = Counter(
            "fx_executes_total", "Execute attempts by outcome", ["outcome"],
            registry=self.registry,
        )
        self.refreshes = Counter(
            "fx_rate_refresh_total", "Rate refreshes by outcome", ["outcome"],
            registry=self.registry,
        )
        self.rate_age = Gauge(
            "fx_rates_age_seconds", "Age of stored rates", ["clock"], registry=self.registry,
        )
        self.rates_stale = Gauge(
            "fx_rates_stale", "1 if quoting is refused because rates are stale",
            registry=self.registry,
        )
