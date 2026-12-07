"""Rolling monthly point-in-time universe helper tests."""
import pandas as pd
import pytest

import quantgpt.market_data as market_data
import quantgpt.universe_service as universe_service


def test_rolling_universe_marks_monthly_membership(monkeypatch):
    members = {
        "2024-01-01": ["sh.600000"],
        "2024-02-01": ["sh.600000", "sz.000001"],
        "2024-03-01": ["sz.000001"],
    }

    def fake_members(name, date):
        return members.get(date, [])

    class FakeFetcher:
        def __init__(self, *args, **kwargs):
            pass

        def fetch_stocks(self, codes, start, end):
            rows = [
                {"trade_date": "2024-01-15", "stock_code": "sh.600000"},
                {"trade_date": "2024-02-15", "stock_code": "sh.600000"},
                {"trade_date": "2024-02-15", "stock_code": "sz.000001"},
                {"trade_date": "2024-03-15", "stock_code": "sh.600000"},
                {"trade_date": "2024-03-15", "stock_code": "sz.000001"},
            ]
            df = pd.DataFrame(rows)
            df["trade_date"] = pd.to_datetime(df["trade_date"])
            return df

    monkeypatch.setattr(universe_service, "members", fake_members)
    monkeypatch.setattr(market_data, "MarketDataFetcher", FakeFetcher)

    df, codes = market_data.fetch_universe_market_data(
        "csi1000", "2024-01-01", "2024-03-31", rolling=True
    )

    assert set(codes) == {"sh.600000", "sz.000001"}
    by = {(str(r.trade_date.date()), r.stock_code): r.in_universe for r in df.itertuples()}
    assert by[("2024-01-15", "sh.600000")] is True
    assert by[("2024-02-15", "sh.600000")] is True
    assert by[("2024-02-15", "sz.000001")] is True
    assert by[("2024-03-15", "sh.600000")] is False  # left after Feb
    assert by[("2024-03-15", "sz.000001")] is True


def test_rolling_false_keeps_fixed_universe(monkeypatch):
    calls = []

    def fake_universe(name, date=None):
        calls.append(date)
        return ["sh.600000"]

    class FakeFetcher:
        def __init__(self, *args, **kwargs):
            pass

        def fetch_stocks(self, codes, start, end):
            return pd.DataFrame({
                "trade_date": pd.to_datetime(["2024-01-15"] * len(codes)),
                "stock_code": codes,
            })

    monkeypatch.setattr(market_data, "get_universe", fake_universe)
    monkeypatch.setattr(market_data, "MarketDataFetcher", FakeFetcher)

    df, codes = market_data.fetch_universe_market_data(
        "csi1000", "2024-01-01", "2024-03-31", rolling=False
    )
    assert calls == ["2024-01-01"]
    assert "in_universe" not in df.columns
    assert codes == ["sh.600000"]
