"""Tests for quantgpt.market_data — pure logic and cache behavior."""

import tempfile

import numpy as np
import pandas as pd
import pytest

from quantgpt.market_data import (
    BENCHMARK_CODES,
    UNIVERSES,
    MarketDataFetcher,
    _from_rq_code,
    _to_rq_code,
    get_universe,
)

# ─── Code conversion ─────────────────────────────────────────────

class TestCodeConversion:
    def test_to_rq_sh(self):
        assert _to_rq_code("sh.600519") == "600519.XSHG"

    def test_to_rq_sz(self):
        assert _to_rq_code("sz.000001") == "000001.XSHE"

    def test_from_rq_sh(self):
        assert _from_rq_code("600519.XSHG") == "sh.600519"

    def test_from_rq_sz(self):
        assert _from_rq_code("000001.XSHE") == "sz.000001"

    def test_roundtrip(self):
        codes = ["sh.600519", "sz.000858", "sh.601318", "sz.300750"]
        for c in codes:
            assert _from_rq_code(_to_rq_code(c)) == c


# ─── Stock code normalization ────────────────────────────────────

class TestNormalize:
    def setup_method(self):
        self.f = MarketDataFetcher()

    def test_baostock_format_passthrough(self):
        assert self.f._normalize_stock_code("sh.600519") == "sh.600519"

    def test_reversed_dot_format(self):
        assert self.f._normalize_stock_code("600519.SH") == "sh.600519"
        assert self.f._normalize_stock_code("000001.SZ") == "sz.000001"

    def test_case_insensitive(self):
        assert self.f._normalize_stock_code("SH.600519") == "sh.600519"
        assert self.f._normalize_stock_code("SZ.000001") == "sz.000001"

    def test_no_dot_prefix(self):
        assert self.f._normalize_stock_code("sh600519") == "sh.600519"
        assert self.f._normalize_stock_code("sz000001") == "sz.000001"


# ─── Universe ────────────────────────────────────────────────────

class TestUniverse:
    def test_small_scale_static(self):
        codes = get_universe("small_scale")
        assert len(codes) == 5
        assert all(c.startswith(("sh.", "sz.")) for c in codes)

    def test_small_scale_matches_constant(self):
        assert get_universe("small_scale") == UNIVERSES["small_scale"]

    def test_unknown_universe_raises(self):
        with pytest.raises(ValueError, match="Unknown universe"):
            get_universe("nonexistent_pool")

    def test_unknown_universe_message_lists_sz50(self):
        """报错文案必须把新增的 sz50 一并列出。"""
        with pytest.raises(ValueError, match="sz50"):
            get_universe("nonexistent_pool")

    def test_sz50_has_rq_index_mapping(self):
        from quantgpt.market_data import _RQ_INDEX_CODES

        assert _RQ_INDEX_CODES["sz50"] == "000016.XSHG"

    def test_bs_constituent_fetch_supports_sz50(self, tmp_path, monkeypatch):
        """旧链路的 baostock 分支也要支持上证50（query_sz50_stocks）。"""
        from types import SimpleNamespace

        from quantgpt import market_data as md

        calls: list[tuple[str, str]] = []

        class FakeRS:
            error_code = "0"

            def __init__(self, rows):
                self.rows = rows
                self.i = -1

            def next(self):
                self.i += 1
                return self.i < len(self.rows)

            def get_row_data(self):
                return self.rows[self.i]

        def query_sz50_stocks(date):
            calls.append(("sz50", date))
            return FakeRS([["2024-06-28", "sh.600000"], ["2024-06-28", "sh.600036"]])

        monkeypatch.setattr(md, "bs", SimpleNamespace(query_sz50_stocks=query_sz50_stocks))
        monkeypatch.setattr(md, "_baostock_login", lambda: True)
        monkeypatch.setattr(md, "_baostock_logout", lambda: None)
        monkeypatch.setattr(md, "_bs_query_count", lambda: None)

        out = md._fetch_index_constituents_bs("sz50", "2024-06-28", tmp_path / "sz50.txt")
        assert calls == [("sz50", "2024-06-28")]
        assert out == ["sh.600000", "sh.600036"]
        assert (tmp_path / "sz50.txt").read_text(encoding="utf-8") == "sh.600000\nsh.600036"


# ─── Benchmark codes ─────────────────────────────────────────────

class TestBenchmarkCodes:
    def test_known_benchmarks(self):
        for name in ("hs300", "zz500", "csi500", "csi1000", "sz50", "sh000001",
                     "full_market", "csi_all"):
            assert name in BENCHMARK_CODES
            info = BENCHMARK_CODES[name]
            assert "baostock" in info
            assert "rqdatac" in info
            assert "name" in info

    def test_csi500_is_zz500_alias(self):
        assert BENCHMARK_CODES["csi500"]["baostock"] == BENCHMARK_CODES["zz500"]["baostock"]

    def test_full_market_is_csi_all_index(self):
        """T26(P6)：中证全指 000985.SH；csi_all 是同指的别名。
        裸码 000985 同时也是个股南京熊猫（000985.SZ）⇒ 只有带 .SH 的星耀请求才是指数。"""
        info = BENCHMARK_CODES["full_market"]
        assert info["name"] == "中证全指"
        assert BENCHMARK_CODES["csi_all"] == info
        assert info["rqdatac"] == "000985.XSHG"
        # 全市场池本身仍未纳入（T26 明确不新增超大 universe）
        assert "full_market" not in UNIVERSES

    def test_sh000001_is_sse_composite(self):
        """T23(P3) 口径：sh000001 是**对照基准**（只在显式选择时生效），但映射本身必须仍在。"""
        info = BENCHMARK_CODES["sh000001"]
        assert info["baostock"] == "sh.000001"
        assert info["rqdatac"] == "000001.XSHG"
        assert info["name"] == "上证指数"

    def test_fetch_benchmark_returns_has_no_builtin_default_anymore(self):
        """T23(P3)：底层不再有默认基准 —— 不显式给名字就报错，不静默挑一个。

        原先 ``fetch_benchmark_returns()`` 悄悄用 hs300，而请求层默认是 sh000001：
        两个默认叠在一起，谁生效取决于调用链。现在必须先 resolve 再取数。
        """
        import inspect

        from quantgpt import market_data as md

        sig = inspect.signature(md.fetch_benchmark_returns)
        assert sig.parameters["benchmark"].default is inspect.Parameter.empty

        for bad in (None, "", "   ", "auto"):
            with pytest.raises(ValueError, match="必须显式"):
                md.fetch_benchmark_returns(bad, "2024-01-01", "2024-01-31")


# ─── Cache path ──────────────────────────────────────────────────

class TestCachePath:
    def test_cache_path_format(self):
        with tempfile.TemporaryDirectory() as td:
            f = MarketDataFetcher(cache_dir=td)
            path = f._cache_path("sh.600519")
            assert path.endswith("sh_600519.parquet")

    def test_different_codes_different_paths(self):
        with tempfile.TemporaryDirectory() as td:
            f = MarketDataFetcher(cache_dir=td)
            assert f._cache_path("sh.600519") != f._cache_path("sz.000001")


# ─── Cache load/save ─────────────────────────────────────────────

class TestCacheRoundtrip:
    def test_load_empty_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            f = MarketDataFetcher(cache_dir=td)
            assert f._load_cache("sh.600519") is None

    def test_save_and_load(self):
        with tempfile.TemporaryDirectory() as td:
            f = MarketDataFetcher(cache_dir=td)
            df = pd.DataFrame({
                "trade_date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
                "stock_code": ["sh.600519", "sh.600519"],
                "close": [1800.0, 1810.0],
            })
            f._save_cache("sh.600519", df)
            loaded = f._load_cache("sh.600519")
            assert loaded is not None
            assert len(loaded) == 2
            assert loaded["trade_date"].dtype == "datetime64[ns]"

    def test_save_empty_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            f = MarketDataFetcher(cache_dir=td)
            f._save_cache("sh.600519", pd.DataFrame())
            assert f._load_cache("sh.600519") is None


# ─── Forward returns ─────────────────────────────────────────────

class TestForwardReturns:
    def test_single_stock(self):
        dates = pd.date_range("2024-01-01", periods=10, freq="B")
        prices = [100 + i for i in range(10)]
        df = pd.DataFrame({
            "stock_code": ["sh.600519"] * 10,
            "trade_date": dates,
            "close": prices,
        })
        f = MarketDataFetcher()
        result = f.calculate_forward_returns(df, periods=[1, 5])
        assert "fwd_ret_1d" in result.columns
        assert "fwd_ret_5d" in result.columns
        assert result["fwd_ret_1d"].iloc[0] == pytest.approx(1 / 100)
        assert pd.isna(result["fwd_ret_1d"].iloc[-1])

    def test_multiple_stocks_independent(self):
        dates = pd.date_range("2024-01-01", periods=5, freq="B")
        df = pd.DataFrame({
            "stock_code": ["sh.600519"] * 5 + ["sz.000001"] * 5,
            "trade_date": list(dates) * 2,
            "close": [100, 110, 120, 130, 140, 200, 210, 220, 230, 240],
        })
        f = MarketDataFetcher()
        result = f.calculate_forward_returns(df, periods=[1])
        stock_a = result[result["stock_code"] == "sh.600519"]
        stock_b = result[result["stock_code"] == "sz.000001"]
        assert stock_a["fwd_ret_1d"].iloc[0] == pytest.approx(10 / 100)
        assert stock_b["fwd_ret_1d"].iloc[0] == pytest.approx(10 / 200)


# ─── fetch_stocks with cache only ────────────────────────────────

class TestFetchStocksCacheOnly:
    def test_returns_cached_data(self):
        with tempfile.TemporaryDirectory() as td:
            f = MarketDataFetcher(cache_dir=td)
            dates = pd.date_range("2024-01-02", "2024-03-29", freq="B")
            df = pd.DataFrame({
                "trade_date": dates,
                "stock_code": ["sh.600519"] * len(dates),
                "close": np.random.uniform(1700, 1900, len(dates)),
                "volume": np.random.uniform(1e6, 5e6, len(dates)),
                "amount": np.random.uniform(1e9, 5e9, len(dates)),
            })
            f._save_cache("sh.600519", df)
            result = f.fetch_stocks(["sh.600519"], "2024-01-02", "2024-03-29")
            assert result is not None
            assert len(result) > 0
            assert "vwap" in result.columns

    def test_vwap_computed(self):
        with tempfile.TemporaryDirectory() as td:
            f = MarketDataFetcher(cache_dir=td)
            dates = pd.date_range("2024-01-02", "2024-01-31", freq="B")
            df = pd.DataFrame({
                "trade_date": dates,
                "stock_code": ["sh.600519"] * len(dates),
                "close": [1800.0] * len(dates),
                "volume": [1_000_000.0] * len(dates),
                "amount": [1_800_000_000.0] * len(dates),
            })
            f._save_cache("sh.600519", df)
            result = f.fetch_stocks(["sh.600519"], "2024-01-02", "2024-01-31")
            assert result is not None
            assert result["vwap"].iloc[0] == pytest.approx(1800.0)
