# -*- coding: utf-8 -*-
"""tools/factor_research/data_loader.py 单测（T8a 研究数据迁移 loader）。

全部用 tmp_path mock parquet：列名契约 / 区间过滤 / qfq 与 raw 区分 /
缺文件与缺列明确报错 / 日期格式两种写法等价 / env 覆盖数据根。
不依赖真实 G:/ptrade 数据目录。
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[1]
_FR = _REPO.parent / "factor_research"
_LOADER = _FR / "data_loader.py"
if not _LOADER.exists():
    pytest.skip(f"缺少 {_LOADER}（tools/factor_research 不在本仓库旁侧）", allow_module_level=True)
sys.path.insert(0, str(_FR))
import data_loader as dl  # noqa: E402

REQUIRED_DAILY = ["trade_date", "code", "open", "high", "low", "close", "volume", "amount"]
REQUIRED_60M = ["code", "datetime", "open", "high", "low", "close", "volume", "amount", "is_final"]
REQUIRED_PERIOD = ["trade_date", "code", "open", "high", "low", "close", "volume", "amount"]
M60_FACTOR = 0.5  # mock 里 q_* = round(raw * 0.5, 4)


def _mk_panel(pdir: Path, year: int, n=15, codes=("600000", "000001"),
              with_raw=True, drop=None, raw_div=2.0):
    """qfq 语义: open/high/low/close 为复权价; raw_close 为不复权价(此处取 close/raw_div)。"""
    pdir.mkdir(parents=True, exist_ok=True)
    dates = pd.bdate_range(f"{year}-01-01", periods=n)
    rows = []
    for i, d in enumerate(dates):
        for j, c in enumerate(codes):
            close = 10.0 + i * 1.0 + j
            ex = "sh" if c.startswith("6") else "sz"
            row = {"trade_date": d, "code": c,
                   "open": close - 1.0, "high": close + 1.0, "low": close - 2.0, "close": close,
                   "volume": 1000 + i, "amount": 1e4 * (i + 1),
                   "turnover": 0.5, "pct_change": 1.0, "amplitude": 3.0, "is_st": False,
                   "vol_ratio": 1.1, "total_mv": 1e9, "float_mv": 1e9, "pe_ttm": 10.0, "pb": 1.0,
                   "stock_code": f"{ex}.{c}"}
            if with_raw:
                row["raw_close"] = close / raw_div
            rows.append(row)
    df = pd.DataFrame(rows)
    if drop:
        df = df.drop(columns=drop)
    df.to_parquet(pdir / f"panel_{year}.parquet", index=False)
    return df


def _mk_60m(xdir: Path, ex: str, code: str, bars=None, with_q=True):
    xdir.mkdir(parents=True, exist_ok=True)
    if bars is None:
        bars = [pd.Timestamp(f"2024-01-02 {t}") for t in ("09:30", "10:30", "11:30")] + \
               [pd.Timestamp("2024-01-03 09:30")]
    dt = pd.to_datetime(bars)
    df = pd.DataFrame({"datetime": dt,
                       "open": 10.0 + dt.day, "high": 11.0 + dt.day, "low": 9.0 + dt.day,
                       "close": 10.5 + dt.day,
                       "volume": [100 * k for k in range(len(dt))],
                       "amount": [1e3 * k for k in range(len(dt))], "is_final": True})
    if with_q:
        import numpy as np
        df["adj_factor"] = M60_FACTOR
        for src, dst in (("open", "q_open"), ("high", "q_high"), ("low", "q_low"), ("close", "q_close")):
            df[dst] = np.round(df[src].astype(float) * M60_FACTOR, 4)
    df.to_parquet(xdir / f"{ex}_{code}.parquet", index=False)
    return df


def _mk_period_panel(pdir: Path, year: int, kind: str, n=8, codes=("600000", "000001"), drop=None):
    """kind='weekly'|'monthly' → panel_{kind}_{YYYY}.parquet（qfq 口径，与 build_weekly_monthly 契约一致）。"""
    pdir.mkdir(parents=True, exist_ok=True)
    if kind == "weekly":
        dates = pd.date_range(f"{year}-01-01", periods=n, freq="W-FRI")
    else:
        dates = pd.date_range(f"{year}-01-01", periods=n, freq="MS") + pd.offsets.MonthEnd(0)
    dates = pd.DatetimeIndex(sorted(pd.to_datetime(dates)))
    rows = []
    for i, d in enumerate(dates):
        for j, c in enumerate(codes):
            close = 20.0 + i * 2.0 + j
            ex = "sh" if c.startswith("6") else "sz"
            rows.append({"trade_date": d, "code": c, "stock_code": f"{ex}.{c}",
                         "open": close - 2.0, "high": close + 3.0, "low": close - 4.0, "close": close,
                         "volume": 10000 * (i + 1), "amount": 1e6 * (i + 1)})
    df = pd.DataFrame(rows)
    if drop:
        df = df.drop(columns=drop)
    df.to_parquet(pdir / f"panel_{kind}_{year}.parquet", index=False)
    return df


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("XINGYAO_DATA_DIR", str(tmp_path / "xingyao"))
    return tmp_path


@pytest.fixture()
def panels(data_root):
    pdir = data_root / "mirror" / "panel"
    _mk_panel(pdir, 2023)
    _mk_panel(pdir, 2024)
    return pdir


# ---------------------------------------------------------------- 基本契约

def test_daily_columns_and_shape(panels):
    d = dl.load_daily_panel(start="20230101")
    for c in REQUIRED_DAILY:
        assert c in d.columns, c
    assert "stock_code" in d.columns
    assert d["trade_date"].dtype == "datetime64[ns]"
    assert set(d["code"]) == {"600000", "000001"}
    assert d["code"].str.fullmatch(r"\d{6}").all()
    assert len(d) == 2 * 15 * 2  # 2 年 × 15 天 × 2 只


def test_range_filter_and_only_needed_years(panels, data_root):
    d = dl.load_daily_panel(start="20240108", end="20240115")
    assert d["trade_date"].min() >= pd.Timestamp("2024-01-08")
    assert d["trade_date"].max() <= pd.Timestamp("2024-01-15")
    assert len(d) < 2 * 15  # 2023 与 2024 前半部分均被过滤掉
    # 2022 文件放损坏内容：end=None 且 start=2024 时不应被读取
    (panels / "panel_2022.parquet").write_bytes(b"not-a-parquet")
    d2 = dl.load_daily_panel(start="20240101", end="20240131")
    assert d2["trade_date"].max() <= pd.Timestamp("2024-01-31")


def test_universe_normalization(panels):
    cases = [(["sh.600000"], {"600000"}), (["SH600000"], {"600000"}),
             (["sh_600000"], {"600000"}), (["600000"], {"600000"}),
             ("\n".join(["sh.600000", "SZ000001", ""]) + "\n", {"600000", "000001"})]
    for uni, want in cases:
        d = dl.load_daily_panel(start="20240101", end="20240131", universe=uni)
        assert set(d["code"]) == want
        if want == {"600000"}:
            assert d["stock_code"].iloc[0] == "sh.600000"


# ---------------------------------------------------------------- qfq / raw

def test_qfq_vs_raw(panels):
    q = dl.load_daily_panel(start="20240101", end="20240131", universe=["600000"], adjust="qfq")
    r = dl.load_daily_panel(start="20240101", end="20240131", universe=["600000"], adjust="raw")
    assert (q["close"] != r["close"]).all()          # 两种口径必须可区分
    assert r["close"].eq(q["close"] / 2.0).all()     # mock 中 raw = qfq/2
    assert "raw_close" not in r.columns
    # 同口径 OHLC: 高/收相对结构保持一致
    assert ((r["high"] / r["close"] - q["high"] / q["close"]).abs() < 1e-12).all()


def test_raw_missing_column_raises(panels, data_root):
    bad = data_root / "bad" / "panel"
    _mk_panel(bad, 2024, with_raw=False)
    with pytest.raises(ValueError, match="raw_close"):
        dl.load_daily_panel(start="20240101", end="20240131", panel_dir=bad, adjust="raw")


def test_invalid_adjust_raises(panels):
    with pytest.raises(ValueError, match="adjust"):
        dl.load_daily_panel(start="20240101", adjust="hfq")


# ---------------------------------------------------------------- 报错路径

def test_missing_year_raises(panels):
    with pytest.raises(FileNotFoundError, match="panel_2025"):
        dl.load_daily_panel(start="20241201", end="20251231")


def test_missing_columns_raises(data_root):
    bad = data_root / "bad" / "panel"
    _mk_panel(bad, 2024, drop=["amount"])
    with pytest.raises(ValueError, match="amount"):
        dl.load_daily_panel(start="20240101", end="20240131", panel_dir=bad)


def test_no_panel_files_raises(data_root):
    with pytest.raises(FileNotFoundError):
        dl.load_daily_panel(start="20240101")


# ---------------------------------------------------------------- 日期格式

def test_date_formats_equivalent(panels):
    a = dl.load_daily_panel(start="20240110", end="20240120")
    b = dl.load_daily_panel(start="2024-01-10", end="2024-01-20")
    pd.testing.assert_frame_equal(a, b)


def test_bad_date_raises(panels):
    with pytest.raises(ValueError, match="YYYYMMDD"):
        dl.load_daily_panel(start="2024/01/01")
    with pytest.raises(ValueError, match="早于"):
        dl.load_daily_panel(start="20241231", end="20240101")


# ---------------------------------------------------------------- 60m（默认 qfq）

def test_60m_defaults_to_qfq_columns(panels, data_root):
    """默认口径必须是 q_*（前复权），列名仍为 open/high/low/close。"""
    xdir = data_root / "xingyao" / "60m"
    raw = _mk_60m(xdir, "sh", "600000")
    d = dl.load_60m(codes=["600000"], start="20240101")
    assert all(c in d.columns for c in REQUIRED_60M)
    assert "q_close" not in d.columns
    assert np.isclose(d["close"].to_numpy(), np.round(raw["close"].to_numpy() * M60_FACTOR, 4)).all()
    assert np.isclose(d["open"].to_numpy(), np.round(raw["open"].to_numpy() * M60_FACTOR, 4)).all()
    # raw 口径显式可选，且与 qfq 可区分
    r = dl.load_60m(codes=["600000"], start="20240101", adjust="raw")
    assert np.allclose(r["close"].to_numpy(), raw["close"].to_numpy())
    assert (r["close"].to_numpy() != d["close"].to_numpy()).all()
    assert np.allclose(r["volume"].to_numpy(), d["volume"].to_numpy())  # 复权不动量


def test_60m_invalid_adjust_raises(panels, data_root):
    xdir = data_root / "xingyao" / "60m"
    _mk_60m(xdir, "sh", "600000")
    with pytest.raises(ValueError, match="adjust"):
        dl.load_60m(codes=["600000"], adjust="hfq")


def test_60m_qfq_missing_q_columns_raises(panels, data_root):
    xdir = data_root / "xingyao" / "60m"
    _mk_60m(xdir, "sh", "600000", with_q=False)
    with pytest.raises(ValueError, match="q_close"):
        dl.load_60m(codes=["600000"])
    # 同一文件用 raw 口径仍可用
    r = dl.load_60m(codes=["600000"], adjust="raw")
    assert len(r) == 4


def test_60m_columns_range_and_codes(panels, data_root):
    xdir = data_root / "xingyao" / "60m"
    _mk_60m(xdir, "sh", "600000")
    _mk_60m(xdir, "sz", "000001")
    d = dl.load_60m(codes=["sh600000", "sh.600000", "SH_600000", "600000"],
                    start="20240101", end="20240102")
    assert all(c in d.columns for c in REQUIRED_60M)
    assert set(d["code"]) == {"sh600000"}            # 去重后只应有一份
    assert d["datetime"].dtype == "datetime64[ns]"
    assert len(d) == 3                               # 2024-01-03 的 bar 被 end 过滤
    assert d["datetime"].max() == pd.Timestamp("2024-01-02 11:30")
    d_all = dl.load_60m(start="20240101")
    assert set(d_all["code"]) == {"sh600000", "sz000001"}
    assert len(d_all) == 8


def test_60m_missing_file_raises(panels, data_root):
    xdir = data_root / "xingyao" / "60m"
    _mk_60m(xdir, "sh", "600000")
    with pytest.raises(FileNotFoundError, match="sh_600111.parquet"):
        dl.load_60m(codes=["600111"])


def test_60m_missing_columns_raises(panels, data_root):
    xdir = data_root / "xingyao" / "60m"
    _mk_60m(xdir, "sh", "600000")
    df = pd.read_parquet(xdir / "sh_600000.parquet").drop(columns=["is_final"])
    df.to_parquet(xdir / "sh_600000.parquet", index=False)
    with pytest.raises(ValueError, match="is_final"):
        dl.load_60m(codes=["600000"])


# ---------------------------------------------------------------- 周线 / 月线

@pytest.fixture()
def periods(data_root):
    pdir = data_root / "mirror"          # 与 build_weekly_monthly 默认落盘位置一致
    _mk_period_panel(pdir, 2023, "weekly")
    _mk_period_panel(pdir, 2024, "weekly")
    _mk_period_panel(pdir, 2023, "monthly")
    _mk_period_panel(pdir, 2024, "monthly")
    return pdir


@pytest.mark.parametrize("kind,loader", [("weekly", "load_weekly"), ("monthly", "load_monthly")])
def test_period_columns_codes_and_range(periods, kind, loader):
    load = getattr(dl, loader)
    d = load(start="20230101")
    for c in REQUIRED_PERIOD:
        assert c in d.columns, c
    assert "stock_code" in d.columns
    assert d["trade_date"].dtype == "datetime64[ns]"
    assert set(d["code"]) == {"600000", "000001"}
    assert d["code"].str.fullmatch(r"\d{6}").all()
    assert len(d) == 2 * 8 * 2
    cut = load(start="20240101", end="20241231")
    assert cut["trade_date"].min() >= pd.Timestamp("2024-01-01")
    assert cut["trade_date"].max() <= pd.Timestamp("2024-12-31")
    assert len(cut) == 2 * 8


@pytest.mark.parametrize("kind,loader", [("weekly", "load_weekly"), ("monthly", "load_monthly")])
def test_period_universe_and_date_formats(periods, kind, loader):
    load = getattr(dl, loader)
    a = load(start="20240101", end="20241231", universe=["sh.600000"])
    b = load(start="2024-01-01", end="2024-12-31", universe="600000")
    assert set(a["code"]) == {"600000"}
    pd.testing.assert_frame_equal(a, b)


@pytest.mark.parametrize("kind,loader,name", [("weekly", "load_weekly", "panel_weekly_2025"),
                                             ("monthly", "load_monthly", "panel_monthly_2025")])
def test_period_missing_year_raises(periods, kind, loader, name):
    load = getattr(dl, loader)
    with pytest.raises(FileNotFoundError, match=name):
        load(start="20241201", end="20251231")


@pytest.mark.parametrize("kind,loader", [("weekly", "load_weekly"), ("monthly", "load_monthly")])
def test_period_missing_columns_raises(periods, data_root, kind, loader):
    bad = data_root / "bad"
    _mk_period_panel(bad, 2024, kind, drop=["amount"])
    with pytest.raises(ValueError, match="amount"):
        getattr(dl, loader)(start="20240101", end="20241231", panel_dir=bad)


@pytest.mark.parametrize("kind,loader", [("weekly", "load_weekly"), ("monthly", "load_monthly")])
def test_period_only_qfq(periods, kind, loader):
    with pytest.raises(ValueError, match="qfq"):
        getattr(dl, loader)(start="20240101", adjust="raw")


@pytest.mark.parametrize("kind,loader", [("weekly", "load_weekly"), ("monthly", "load_monthly")])
def test_period_no_files_raises(data_root, kind, loader):
    with pytest.raises(FileNotFoundError):
        getattr(dl, loader)(start="20240101")


def test_period_panel_dir_can_point_at_subdir(data_root):
    """兼容放在 panel/ 子目录下的写法。"""
    sub = data_root / "mirror" / "panel_sub"
    _mk_period_panel(data_root / "mirror", 2024, "weekly")
    d = dl.load_weekly(start="20240101", end="20241231", panel_dir=data_root / "mirror")
    assert len(d) > 0
    sub.mkdir(parents=True, exist_ok=True)
    _mk_period_panel(sub, 2024, "monthly")
    d2 = dl.load_monthly(start="20240101", end="20241231", panel_dir=data_root / "mirror")
    assert len(d2) > 0


# ---------------------------------------------------------------- 辅助函数

def test_parse_and_env_overrides(panels, data_root, monkeypatch):
    assert dl.parse_stock_code("sh.600000") == ("sh", "600000")
    assert dl.parse_stock_code("SZ_000001") == ("sz", "000001")
    assert dl.parse_stock_code("600000") == ("sh", "600000")
    assert dl.parse_stock_code("920000") == ("bj", "920000")
    assert dl.code_key("SZ000001") == "sz000001"
    with pytest.raises(ValueError):
        dl.parse_stock_code("hello")
    # panel_dir 可直接指向 panel 目录本体
    d = dl.load_daily_panel(start="20240101", end="20240110", panel_dir=panels)
    assert len(d) > 0
