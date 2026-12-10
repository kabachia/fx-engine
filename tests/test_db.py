import sqlite3
import threading
from decimal import Decimal

import pytest

from fx_engine.accounts import create_customer, credit_customer, get_balances
from fx_engine.db import connect, transaction
from fx_engine.errors import CustomerNotFound
from fx_engine.money import Currency


def test_connection_pragmas(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert conn.isolation_level is None


def test_schema_rejects_negative_balance(conn):
    # I3 is enforced by the database itself, not only by application code.
    customer = create_customer(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO balances (customer_id, currency, amount_minor) VALUES (?, 'USD', -1)",
            (customer,),
        )


def test_schema_rejects_unknown_customer(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO balances (customer_id, currency, amount_minor) VALUES ('ghost', 'USD', 1)"
        )


def test_transaction_rolls_back_every_write_on_error(conn):
    customer = create_customer(conn)
    with pytest.raises(RuntimeError):
        with transaction(conn, immediate=True):
            conn.execute(
                "INSERT INTO balances VALUES (?, 'USD', 100)", (customer,)
            )
            raise RuntimeError("crash after first write")
    assert conn.execute("SELECT COUNT(*) FROM balances").fetchone()[0] == 0
    assert not conn.in_transaction


def test_new_customer_has_zero_balances(conn):
    customer = create_customer(conn)
    balances = get_balances(conn, customer)
    assert balances == {c: Decimal(0) for c in Currency}


def test_credit_accumulates(conn):
    customer = create_customer(conn)
    credit_customer(conn, customer, Currency.KES, Decimal("100.50"))
    credit_customer(conn, customer, Currency.KES, Decimal("0.75"))
    assert get_balances(conn, customer)[Currency.KES] == Decimal("101.25")


def test_unknown_customer(conn):
    with pytest.raises(CustomerNotFound):
        get_balances(conn, "ghost")
    with pytest.raises(CustomerNotFound):
        credit_customer(conn, "ghost", Currency.USD, Decimal("1.00"))


def test_concurrent_credits_are_not_lost(db_path, conn):
    """Many threads, own connections, same balance row: no lost updates."""
    customer = create_customer(conn)
    threads, per_thread, errors = 20, 10, []
    start = threading.Barrier(threads)

    def worker():
        c = connect(db_path)
        try:
            start.wait()
            for _ in range(per_thread):
                credit_customer(c, customer, Currency.USD, Decimal("0.01"))
        except Exception as exc:  # surfaced via the assertion below
            errors.append(exc)
        finally:
            c.close()

    pool = [threading.Thread(target=worker) for _ in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()

    assert errors == []
    assert get_balances(conn, customer)[Currency.USD] == Decimal("2.00")
