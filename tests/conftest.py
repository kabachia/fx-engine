from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from fx_engine.config import Settings
from fx_engine.db import connect, init_schema
from fx_engine.money import Currency
from fx_engine.rates import refresh_rates

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
MIDS = {
    Currency.USD: Decimal(1),
    Currency.EUR: Decimal("0.9213"),
    Currency.KES: Decimal("129.15"),
    Currency.NGN: Decimal("1545.32"),
}


class FakeProvider:
    name = "fake"

    def __init__(self, mids=MIDS, published=NOW - timedelta(hours=2)):
        self.mids, self.published = dict(mids), published

    def fetch(self):
        return dict(self.mids), self.published


@pytest.fixture
def settings(db_path):
    return Settings(db_path=db_path)


@pytest.fixture
def db_path(tmp_path):
    """A file-backed database: concurrency tests need real SQLite locking."""
    path = str(tmp_path / "fx.db")
    conn = connect(path)
    init_schema(conn)
    conn.close()
    return path


@pytest.fixture
def conn(db_path):
    c = connect(db_path)
    yield c
    c.close()


@pytest.fixture
def rates(conn, settings):
    """Fresh rates as of NOW."""
    return refresh_rates(conn, FakeProvider(), settings, NOW)
