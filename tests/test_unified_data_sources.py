"""Public research data entry points never fall back to retired providers."""

import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from quantgpt import fundamental_data, market_data, neutralize, pit_fundamentals


def retired(*args, **kwargs):
    pytest.fail("Retired data provider was called")


def test_missing_daily_mirror_does_not_use_legacy_even_with_old_env(monkeypatch):
    monkeypatch.setenv("QUANTGPT_DATA_SOURCE", "legacy")
    monkeypatch.setenv("QUANTGPT_OFFLINE", "0")
    monkeypatch.setattr(market_data, "_mirror_file_path", lambda code: None)
    monkeypatch.setattr(market_data.MarketDataFetcher, "_fetch_stocks_legacy", retired)
    assert market_data.MarketDataFetcher().fetch_stocks(["sh.600000"], "2024-01-01", "2024-01-31") is None


def test_missing_index_members_do_not_use_legacy_provider(monkeypatch):
    monkeypatch.setattr(market_data, "_try_xingyao_universe", lambda *a: None)
    monkeypatch.setattr(market_data, "_fetch_index_constituents", retired)
    with pytest.raises(ValueError, match="XingYao"):
        market_data.get_universe("hs300", "2024-01-02")


def test_benchmark_missing_does_not_use_legacy_provider(monkeypatch, tmp_path):
    monkeypatch.setattr(market_data, "_try_xingyao_benchmark", lambda *a: None)
    monkeypatch.setattr(market_data, "CACHE_ONLY", True)
    monkeypatch.setattr(market_data.adata_backend, "fetch_benchmark_returns", retired)
    with pytest.raises(ValueError, match="XingYao"):
        market_data.fetch_benchmark_returns("hs300", "2024-01-01", "2024-01-31", str(tmp_path))


def test_missing_fundamentals_do_not_fall_back_to_legacy(monkeypatch):
    def missing(*a, **k):
        raise pit_fundamentals.FundamentalDataUnavailable("PIT missing", fields=["roe"])

    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "auto")
    monkeypatch.setattr(pit_fundamentals, "enrich_market_data_pit", missing)
    monkeypatch.setattr(fundamental_data, "enrich_with_fundamentals_rq", retired)
    monkeypatch.setattr(fundamental_data.FundamentalDataFetcher, "fetch_fundamentals", retired)
    frame = pd.DataFrame({"stock_code": ["sh.600000"], "trade_date": pd.to_datetime(["2024-01-02"])})
    with pytest.raises(pit_fundamentals.FundamentalDataUnavailable, match="PIT missing"):
        fundamental_data.enrich_market_data(frame, {"roe"}, ["sh.600000"], "2024-01-01", "2024-01-31")


def test_industry_missing_does_not_log_in_to_baostock(monkeypatch, tmp_path):
    monkeypatch.setattr(neutralize, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setitem(sys.modules, "baostock", SimpleNamespace(login=retired, logout=lambda: None))
    assert neutralize.get_industry_data(["sh.600000"]) is None


def test_legacy_refresh_never_dispatches(monkeypatch):
    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.setattr(market_data, "_refresh_all_cached_stocks_impl", retired)
    with pytest.raises(RuntimeError, match="stockdb"):
        market_data.refresh_all_cached_stocks()
