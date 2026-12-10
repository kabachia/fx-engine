from datetime import timedelta

from fx_engine.config import Settings


def test_from_env_defaults_match_spec(monkeypatch):
    for name in ("FX_DB_PATH", "FX_RATES_URL", "FX_FETCH_TIMEOUT_S",
                 "FX_REFRESH_INTERVAL_S", "FX_MAX_FETCH_AGE_S"):
        monkeypatch.delenv(name, raising=False)
    assert Settings.from_env() == Settings()


def test_from_env_overrides(monkeypatch):
    monkeypatch.setenv("FX_DB_PATH", "/tmp/x.db")
    monkeypatch.setenv("FX_FETCH_TIMEOUT_S", "0.5")
    monkeypatch.setenv("FX_MAX_FETCH_AGE_S", "5")
    monkeypatch.setenv("FX_REFRESH_INTERVAL_S", "3600")
    s = Settings.from_env()
    assert s.db_path == "/tmp/x.db" and s.fetch_timeout_s == 0.5
    assert s.max_fetch_age == timedelta(seconds=5)
    assert s.refresh_interval == timedelta(hours=1)
    assert s.max_published_age == timedelta(hours=26)  # not overridable
