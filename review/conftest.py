"""Run the unmodified planted_bugs/ code against a throwaway database."""

import sys
from pathlib import Path

import pytest

PLANTED = Path(__file__).resolve().parent.parent / "planted_bugs"
sys.path.insert(0, str(PLANTED))

import db  # noqa: E402  (planted_bugs/db.py)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fx.db")  # never touch planted_bugs/fx.db
    db.init_db()
