import pytest

from fx_engine.db import connect, init_schema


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
