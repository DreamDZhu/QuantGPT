"""T3 基准指数服务单测（假 HTTP / 合成日线，不触网）。

覆盖: INDEX_CODES 映射与别名(csi500→zz500 共用缓存、T26 的 full_market/csi_all→000985.SH) /
日K 分段（≤360 天窗口、区间必须连续覆盖）/ 缓存列与原子写 / 增量合并去重（新值覆盖旧值）/
缓存命中不再联网 / ret = close.pct_change（首行 NaN 只在"整条序列真正的第一根"保留）/
未知指数不发请求 / 星耀异常·truncated·行数不符·串数据·**点位量级不像指数** → BenchmarkServiceError /
market_data 优先与回退。

真实探针在文件末尾，标 @pytest.mark.integration，默认 skip（XY_INTEGRATION=1 才跑）。
"""
from __future__ import annotations

import logging
import os
import re
from datetime import date, timedelta
from typing import Any, Iterable

import pandas as pd
import pytest

from quantgpt import benchmark_service, market_data
from quantgpt.benchmark_service import (
    INDEX_CODES,
    MAX_WINDOW_DAYS,
    BenchmarkServiceError,
    cache_path,
    get_benchmark,
    load_cache,
    normalize_date,
    windows,
)
from quantgpt.xingyao_client import XingYao, XingYaoError

logger = logging.getLogger(__name__)
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"

BASE_CLOSE = {
    "000300": 3000.0,
    "000905": 5000.0,
    "000852": 6000.0,
    "000001": 2500.0,  # 上证指数
    "000016": 2800.0,  # 上证50
    "000985": 2150.0,  # 中证全指（T26 合成基准；真实 2013-01-04 收盘是 2745.9952，这里只为与其它基准量级分明）
}


# ------------------------------------------------------------------ 夹具与合成数据


@pytest.fixture(autouse=True)
def xy_cache_dir(tmp_path, monkeypatch):
    """所有测试的星耀基准缓存重定向到 tmp_path，不碰 data/。"""
    monkeypatch.setenv("QUANTGPT_BENCHMARK_XINGYAO_DIR", str(tmp_path))
    return tmp_path


def parse(value: str) -> date:
    return date(int(value[:4]), int(value[4:6]), int(value[6:8]))


_EPOCH = date(2000, 1, 3)  # 周一：合成数据按「绝对日期」而不是「窗口内序号」取值，跨窗口可复现


def business_index(day: date) -> int:
    """自 _EPOCH 起的工作日序号（确定性：同一天在任何窗口里得到同一个值）。"""
    days = (day - _EPOCH).days
    full_weeks, remainder = divmod(days, 7)
    count = full_weeks * 5
    epoch_weekday = _EPOCH.weekday()
    for offset in range(remainder):
        if (epoch_weekday + offset) % 7 < 5:
            count += 1
    return count


def synth_rows(code: str, start: str, end: str, *, revision: float = 0.0) -> list[dict[str, Any]]:
    """工作日内每日一根、收盘价单调递增的合成日线（与星耀日K 行同构：code 是 6 位裸码）。"""
    digits = re.sub(r"\D", "", str(code))
    base = BASE_CLOSE[digits]
    cur, last = parse(start), parse(end)
    rows: list[dict[str, Any]] = []
    while cur <= last:
        if cur.weekday() < 5:
            index = business_index(cur)
            rows.append(
                {
                    "code": digits,
                    "open": base,
                    "high": base,
                    "low": base,
                    "close": round(base + index * 0.5 + revision, 4),
                    "volume": 1000,
                    "amount": 1.0,
                    "date": cur.strftime("%Y-%m-%d"),
                    "is_final": True,
                }
            )
        cur += timedelta(days=1)
    return rows


class FakeXingYao:
    """假客户端：记录每次 kline 调用，按请求区间合成日线。"""

    def __init__(
        self,
        *,
        error: Exception | None = None,
        rows_for: Any | None = None,
        truncated: bool = False,
        n_offset: int = 0,
        override_code: str | None = None,
    ) -> None:
        self.error = error
        self.rows_for = rows_for  # callable(codes, start, end) -> rows
        self.truncated = truncated
        self.n_offset = n_offset
        self.override_code = override_code
        self.calls: list[dict[str, Any]] = []

    def kline(
        self,
        codes: Iterable[str],
        period: str,
        start: str | None = None,
        end: str | None = None,
        source: str = "db",
        **kwargs: Any,
    ) -> dict[str, Any]:
        code_list = [str(c) for c in codes]
        self.calls.append({"codes": code_list, "period": period, "start": start, "end": end, "source": source})
        if self.error is not None:
            raise self.error
        if self.rows_for is not None:
            rows = list(self.rows_for(code_list, start, end))
        else:
            rows = synth_rows(self.override_code or code_list[0], str(start), str(end))
        return {
            "rows": rows,
            "n": len(rows) + self.n_offset,
            "truncated": self.truncated,
            "missing": [],
            "period": period,
            "adjust": "bfq",
            "start": int(start) if start else 0,
            "end": int(end) if end else 0,
            "source": source,
        }


def call_windows(fake: FakeXingYao) -> list[tuple[date, date]]:
    out = []
    for call in fake.calls:
        out.append((parse(str(call["start"])), parse(str(call["end"]))))
    return out


# ------------------------------------------------------------------ 映射与别名


def test_index_codes_maps_the_benchmarks_including_sse_composite() -> None:
    """T10 的映射 + T23 的口径：基准表必须含 sz50 与 sh000001（后者是**对照基准**，
    只有显式选择才生效，不再当默认）；T26 起还含中证全指 full_market/csi_all。"""
    assert INDEX_CODES == {
        "hs300": "000300.SH",
        "zz500": "000905.SH",
        "csi500": "000905.SH",
        "csi1000": "000852.SH",
        "sh000001": "000001.SH",
        "sz50": "000016.SH",
        "full_market": "000985.SH",
        "csi_all": "000985.SH",
    }
    assert "csi2000" not in INDEX_CODES


def test_reference_benchmark_aliases_map_to_their_own_cache_files(tmp_path) -> None:
    """T23(P3) 迁移：sh000001 是显式才生效的对照基准，但一旦被显式选中仍要独立缓存。"""
    from quantgpt.benchmark_service import canonical_name

    assert canonical_name("sh000001") == "sh000001"
    assert canonical_name("sz50") == "sz50"
    assert cache_path("sh000001") == tmp_path / "sh000001.parquet"
    assert cache_path("sh000001") != cache_path("hs300")

    df = get_benchmark("sh000001", "2024-01-01", "2024-03-29", client=FakeXingYao())
    assert cache_path("sh000001").exists()
    assert len(df) > 50
    assert (df["close"] > 1000).all()  # 指数点位量级，不是个股价格


def test_four_benchmarks_are_four_distinct_series(tmp_path) -> None:
    """T10 验收 4：四个池配对基准 + 对照基准必须各自非空且互不相同（不串数据）。"""
    names = ("sh000001", "sz50", "hs300", "zz500", "csi1000")
    frames = {name: get_benchmark(name, "2024-01-01", "2024-03-29", client=FakeXingYao()) for name in names}
    last = {name: float(df["close"].iloc[-1]) for name, df in frames.items()}

    assert all(len(df) > 50 for df in frames.values())
    assert all(list(df.columns) == ["trade_date", "close", "ret"] for df in frames.values())
    assert all((df["ret"].iloc[1:].notna()).all() for df in frames.values())
    assert len(set(last.values())) == len(names)
    for a in names:
        for b in names:
            if a != b:
                assert abs(last[a] - last[b]) > 100, (a, b, last[a], last[b])


def test_sse_composite_is_not_confused_with_stock_000001(monkeypatch, tmp_path) -> None:
    """000001.SH 与 000001.SZ（平安银行）裸码同为 000001：请求方必须是指数，返回码必须一致。"""
    fake = FakeXingYao(override_code="000001")
    get_benchmark("sh000001", "2024-01-01", "2024-01-31", client=fake)
    assert [c["codes"] for c in fake.calls] == [["000001.SH"]]
    assert all(c["source"] == "sdk" for c in fake.calls)

    before = load_cache("sh000001")
    assert before is not None and len(before) > 0

    wrong = FakeXingYao(override_code="000905")
    with pytest.raises(BenchmarkServiceError, match="不匹配"):
        # 换一段缓存没有覆盖的区间，确保真的发出了请求
        get_benchmark("sh000001", "2024-02-01", "2024-02-29", client=wrong)
    assert [c["codes"] for c in wrong.calls] == [["000001.SH"]]

    after = load_cache("sh000001")
    assert after is not None and len(after) == len(before)  # 串数据被拒绝 ⇒ 缓存原样保留


def test_unknown_or_unsupported_benchmark_raises_without_http_call() -> None:
    for name in ("csi2000", "not-an-index"):
        fake = FakeXingYao()
        with pytest.raises(BenchmarkServiceError, match="不支持"):
            get_benchmark(name, "2024-01-01", "2024-03-01", client=fake)
        assert fake.calls == []


def test_alias_csi500_and_zz500_share_the_same_index_and_cache(tmp_path) -> None:
    fake = FakeXingYao()
    df = get_benchmark("csi500", "2024-01-01", "2024-03-29", client=fake)
    assert [c["codes"] for c in fake.calls] == [["000905.SH"]]
    assert cache_path("csi500") == cache_path("zz500")
    assert cache_path("zz500").exists()

    # 别名读同一份缓存：zz500 不再发任何请求
    second = FakeXingYao()
    again = get_benchmark("zz500", "2024-01-01", "2024-03-29", client=second)
    assert second.calls == []
    assert again.equals(df)


# ------------------------------------------------------------------ T26(P6) 中证全指 full_market


def test_full_market_and_csi_all_map_to_000985_and_share_one_cache_file(tmp_path) -> None:
    """T26：full_market → 000985.SH，别名 csi_all 同指 ⇒ 只有一份缓存 full_market.parquet。"""
    from quantgpt.benchmark_service import canonical_name, index_code

    assert index_code("full_market") == "000985.SH"
    assert index_code("csi_all") == "000985.SH"
    assert canonical_name("full_market") == "full_market"
    assert canonical_name("csi_all") == "full_market"
    assert canonical_name("  CSI_ALL ") == "full_market"  # 既有口径：大小写/空白容错

    assert cache_path("full_market") == tmp_path / "full_market.parquet"
    assert cache_path("csi_all") == cache_path("full_market")
    assert cache_path("full_market") != cache_path("hs300")


def test_full_market_requests_the_suffixed_index_and_the_alias_reuses_the_cache(tmp_path) -> None:
    """请求侧必须带 .SH（裸码 000985 也是个股 000985.SZ）；别名读到同一份缓存不再联网。"""
    fake = FakeXingYao()
    df = get_benchmark("full_market", "2015-01-01", "2015-03-31", client=fake)
    assert [c["codes"] for c in fake.calls] == [["000985.SH"]]
    assert all(c["source"] == "sdk" for c in fake.calls)  # db 会把 000985 解析成个股，禁止用
    assert cache_path("full_market").exists()
    assert len(df) > 50
    assert (df["close"] > 1000).all()  # 指数点位量级

    second = FakeXingYao()
    again = get_benchmark("csi_all", "2015-01-01", "2015-03-31", client=second)
    assert second.calls == []
    assert again.equals(df)


def test_full_market_is_a_sixth_distinct_series_from_the_existing_benchmarks(tmp_path) -> None:
    """T26 验收：full_market 与五个既有基准互不相同（不串数据），且是指数量级。"""
    names = ("full_market", "sh000001", "sz50", "hs300", "zz500", "csi1000")
    frames = {name: get_benchmark(name, "2015-01-01", "2015-03-31", client=FakeXingYao()) for name in names}
    last = {name: float(df["close"].iloc[-1]) for name, df in frames.items()}

    assert all(len(df) > 50 for df in frames.values())
    assert all(list(df.columns) == ["trade_date", "close", "ret"] for df in frames.values())
    assert all(df["close"].gt(1000).all() for df in frames.values())
    assert len(set(last.values())) == len(names)
    for a in names:
        for b in names:
            if a != b:
                assert abs(last[a] - last[b]) > 100, (a, b, last[a], last[b])


def test_full_market_contaminated_with_stock_000985_sz_is_rejected_before_writing(tmp_path) -> None:
    """防裸码串指（实测）：source=db 对 000985.SH 返回的是 000985.SZ（南京熊猫，close 14~24）。
    返回码与请求码一致但点位量级不对 ⇒ 判定取到个股，抛错且不落盘。"""
    def stock_rows(codes, start, end):
        rows = synth_rows(codes[0], start, end)
        for offset, row in enumerate(rows):  # 个股价格量级（十几元）
            row["close"] = round(12.0 + offset * 0.01, 4)
        return rows

    fake = FakeXingYao(rows_for=stock_rows)
    with pytest.raises(BenchmarkServiceError, match="下界|个股"):
        get_benchmark("full_market", "2015-01-01", "2015-03-31", client=fake)
    assert [c["codes"] for c in fake.calls] == [["000985.SH"]]
    assert not cache_path("full_market").exists()


def test_a_single_stray_low_close_row_is_dropped_not_treated_as_contamination(tmp_path, caplog) -> None:
    """过半判据：一条异常低价行只丢弃并告警，不把整条指数判成串数据。"""
    target = "2015-01-15"

    def rows(codes, start, end):
        out = synth_rows(codes[0], start, end)
        for row in out:
            if row["date"] == target:
                row["close"] = 12.5
        return out

    with caplog.at_level(logging.WARNING, logger="quantgpt.benchmark_service"):
        df = get_benchmark("full_market", "2015-01-01", "2015-03-31", client=FakeXingYao(rows_for=rows))

    assert target not in {d.date().isoformat() for d in df["trade_date"]}
    assert len(df) > 50
    assert (df["close"] > 1000).all()
    assert any("点位下界" in rec.message for rec in caplog.records), caplog.text
    cached = load_cache("full_market")
    assert cached is not None and target not in {d.date().isoformat() for d in cached["trade_date"]}


def test_full_market_maps_to_the_csi_all_display_name(monkeypatch, tmp_path) -> None:
    """T26：Series 的显示名必须是「中证全指」，别名 full_market/csi_all 同值（否则结果页会错标）。"""
    frame = synthetic_frame()

    def fake_get_benchmark(name, start=None, end=None, client=None):
        return frame

    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.delenv("QUANTGPT_OFFLINE", raising=False)
    monkeypatch.setattr(benchmark_service, "get_benchmark", fake_get_benchmark)

    for name in ("full_market", "csi_all"):
        out = market_data.fetch_benchmark_returns(name, "2015-01-01", "2015-03-31", cache_dir=str(tmp_path / "legacy"))
        assert out is not None and len(out) > 0
        assert out.name == "中证全指" == market_data.BENCHMARK_CODES[name]["name"]
        assert market_data.BENCHMARK_CODES["csi_all"] == market_data.BENCHMARK_CODES["full_market"]


# ------------------------------------------------------------------ 分段（窗口）


def test_windows_are_contiguous_and_within_the_366_day_limit() -> None:
    wins = windows(date(2014, 1, 1), date(2026, 12, 5))
    assert len(wins) >= 4
    assert wins[0][0] <= date(2014, 1, 1)
    assert wins[-1][1] == date(2026, 12, 5)
    for index in range(1, len(wins)):
        assert wins[index][0] == wins[index - 1][1] + timedelta(days=1)  # 无空洞、无重叠
    for start, end in wins:
        assert 0 < (end - start).days + 1 <= 366
        assert (end - start).days + 1 <= MAX_WINDOW_DAYS + 1


def test_windows_reject_inverted_range() -> None:
    with pytest.raises(ValueError):
        windows(date(2024, 6, 1), date(2024, 1, 1))


def test_long_range_fetch_is_split_into_multiple_requests(xy_cache_dir) -> None:
    """2014→2026 必须拆成多次 ≤366 天的请求（单次区间上限），且区间拼满整个请求范围。"""
    fake = FakeXingYao()
    df = get_benchmark("hs300", "2014-01-01", "2026-12-04", client=fake)

    wins = call_windows(fake)
    assert len(wins) >= 4
    assert len({tuple(w) for w in wins}) == len(wins)  # 不重复请求同一窗口
    for start, end in wins:
        assert (end - start).days + 1 <= 366
    covered = sorted(wins)
    assert covered[0][0] <= date(2014, 1, 1)
    assert covered[-1][1] == date(2026, 12, 4)
    for index in range(1, len(covered)):
        assert covered[index][0] <= covered[index - 1][1] + timedelta(days=1)

    for call in fake.calls:
        assert call["codes"] == ["000300.SH"]
        assert call["period"] == "day"
        assert call["source"] == "sdk"  # 日线历史走 sdk（本地库只有 2023+）

    assert len(df) > 2500
    assert df["trade_date"].min() == pd.Timestamp("2014-01-01")
    assert df["trade_date"].max() == pd.Timestamp("2026-12-04")


def test_short_range_is_a_single_request() -> None:
    fake = FakeXingYao()
    df = get_benchmark("hs300", "2024-01-01", "2024-02-01", client=fake)
    assert len(fake.calls) == 1
    assert len(df) > 0


def test_cached_range_is_not_refetched_and_cache_only_hit_makes_no_request(tmp_path) -> None:
    first = FakeXingYao()
    get_benchmark("hs300", "2024-01-01", "2024-12-31", client=first)
    assert first.calls

    second = FakeXingYao()
    df = get_benchmark("hs300", "2024-02-01", "2024-06-28", client=second)
    assert second.calls == []
    assert df["trade_date"].min() == pd.Timestamp("2024-02-01")
    assert df["trade_date"].max() == pd.Timestamp("2024-06-28")


def test_cache_tail_is_refetched_when_request_reaches_beyond_the_cache(tmp_path) -> None:
    """明确策略：请求终点比缓存更新 ⇒ 尾部缺口必须补（缓存不覆盖未来）。"""
    first = FakeXingYao()
    get_benchmark("hs300", "2024-01-01", "2024-06-28", client=first)

    second = FakeXingYao()
    df = get_benchmark("hs300", "2024-01-01", "2024-09-30", client=second)
    assert second.calls  # 尾部有缺口 ⇒ 要联网补
    assert df["trade_date"].max() == pd.Timestamp("2024-09-30")
    cached = load_cache("hs300")
    assert cached is not None and cached["trade_date"].max() == pd.Timestamp("2024-09-30")

    third = FakeXingYao()
    get_benchmark("hs300", "2024-01-01", "2024-09-30", client=third)
    assert third.calls == []  # 补齐后同一区间不再请求


def test_incremental_fetch_only_requests_the_uncovered_gaps(tmp_path) -> None:
    seeded = FakeXingYao()
    get_benchmark("hs300", "2020-01-01", "2024-12-31", client=seeded)
    covered_min = parse(str(seeded.calls[0]["start"]))  # 首窗带 overlap，早于 2020-01-01
    assert covered_min < date(2020, 1, 1)

    fake = FakeXingYao()
    df = get_benchmark("hs300", "2018-01-01", "2026-12-31", client=fake)
    wins = call_windows(fake)
    assert wins  # 仍有缺口要补
    for start, end in wins:
        assert not (start >= covered_min and end <= date(2024, 12, 31)), "已覆盖的窗口不该再请求"
    assert len(wins) < len(windows(date(2018, 1, 1), date(2026, 12, 31)))

    full = get_benchmark("hs300", "2018-01-01", "2026-12-31", client=FakeXingYao())
    assert full.equals(df)
    assert full["trade_date"].is_unique


# ------------------------------------------------------------------ 缓存写读


def test_get_benchmark_frame_shape_and_dtype(tmp_path) -> None:
    df = get_benchmark("hs300", "2024-01-01", "2024-03-29", client=FakeXingYao())
    assert list(df.columns) == ["trade_date", "close", "ret"]
    assert str(df["trade_date"].dtype).startswith("datetime64")
    assert df["close"].dtype == "float64" and df["ret"].dtype == "float64"
    assert df["trade_date"].is_monotonic_increasing and df["trade_date"].is_unique
    assert df["trade_date"].min() >= pd.Timestamp("2024-01-01")
    assert df["trade_date"].max() == pd.Timestamp("2024-03-29")

    path = cache_path("hs300")
    assert path.parent == tmp_path and path.name == "hs300.parquet"
    cached = pd.read_parquet(path)
    assert list(cached.columns) == ["trade_date", "close", "ret"]
    assert len(cached) >= len(df)  # 缓存含首窗 overlap
    assert [p.name for p in tmp_path.iterdir() if ".tmp" in p.name] == []
    assert [p.name for p in tmp_path.iterdir()] == ["hs300.parquet"]


def test_atomic_write_keeps_old_cache_and_leaves_no_temp_file(tmp_path, monkeypatch) -> None:
    get_benchmark("hs300", "2024-01-01", "2024-01-31", client=FakeXingYao())
    before = pd.read_parquet(cache_path("hs300"))

    def boom(df: pd.DataFrame, path) -> None:
        raise OSError("写盘失败")

    monkeypatch.setattr(benchmark_service, "_write_parquet_frame", boom)
    with pytest.raises(OSError, match="写盘失败"):
        get_benchmark("hs300", "2024-02-01", "2024-02-29", client=FakeXingYao())

    after = pd.read_parquet(cache_path("hs300"))
    assert len(after) == len(before)  # 旧缓存原样保留
    assert [p.name for p in tmp_path.iterdir() if ".tmp" in p.name] == []


def test_incremental_merge_dedupes_and_prefers_newer_close(tmp_path) -> None:
    get_benchmark("hs300", "2024-01-01", "2024-03-31", client=FakeXingYao())
    first = pd.read_parquet(cache_path("hs300"))
    # 两次请求都会覆盖 2024-02-05 这一天（第二次的窗口带 overlap），才能验证「后到的新值胜出」
    shared_row = first[first["trade_date"] >= pd.Timestamp("2024-02-05")].iloc[0]
    shared = shared_row["trade_date"]
    old_close = float(shared_row["close"])

    # 再拉一段重叠区间，同一天的收盘价被上游修订（+100）→ 新值覆盖旧值
    revised = lambda codes, start, end: synth_rows(codes[0], start, end, revision=100.0)
    get_benchmark("hs300", "2024-02-01", "2024-05-31", client=FakeXingYao(rows_for=revised))

    merged = pd.read_parquet(cache_path("hs300"))
    assert merged["trade_date"].is_unique and merged["trade_date"].is_monotonic_increasing
    row = merged[merged["trade_date"] == shared]
    assert len(row) == 1
    assert float(row["close"].iloc[0]) == pytest.approx(old_close + 100.0)
    assert merged["trade_date"].max() == pd.Timestamp("2024-05-31")
    assert merged["ret"].iloc[0] != merged["ret"].iloc[0]  # 真正的第一行仍是 NaN


def test_load_cache_returns_none_when_missing_empty_or_bad_shape(tmp_path) -> None:
    assert load_cache("hs300") is None

    get_benchmark("hs300", "2024-01-01", "2024-01-31", client=FakeXingYao())
    assert load_cache("hs300") is not None

    cache_path("hs300").write_bytes(b"not a parquet at all")
    assert load_cache("hs300") is None

    pd.DataFrame({"foo": [1], "bar": [2]}).to_parquet(cache_path("hs300"))
    assert load_cache("hs300") is None

    pd.DataFrame({"trade_date": [], "close": [], "ret": []}).to_parquet(cache_path("hs300"))
    assert load_cache("hs300") is None


# ------------------------------------------------------------------ ret 口径


def test_ret_is_close_pct_change_with_first_row_nan_when_no_predecessor(tmp_path) -> None:
    """合成日线从 2024-01-01 之前没有任何数据 ⇒ 整条序列第一根 ret=NaN（明确策略）。"""
    df = get_benchmark("hs300", "2024-01-01", "2024-03-31", client=FakeXingYao())
    cached = load_cache("hs300")
    assert cached is not None

    assert pd.isna(cached["ret"].iloc[0])
    assert len(cached[~cached["ret"].isna()]) == len(cached) - 1
    expected = cached["close"].pct_change()
    assert (cached["ret"] - expected).abs().max() < 1e-12
    assert cached["ret"].iloc[1:].notna().all()

    # 抽查一个具体数值：ret[i] = close[i]/close[i-1] - 1
    i = 3
    manual = float(cached["close"].iloc[i]) / float(cached["close"].iloc[i - 1]) - 1.0
    assert cached["ret"].iloc[i] == pytest.approx(manual)


def test_first_returned_row_has_real_ret_when_cache_has_a_preceding_bar(tmp_path) -> None:
    get_benchmark("hs300", "2024-01-01", "2024-12-31", client=FakeXingYao())
    df = get_benchmark("hs300", "2024-06-01", "2024-06-30", client=FakeXingYao())
    assert df["ret"].notna().all()  # 有前一根 ⇒ 首行 ret 是真实值，不是 NaN
    assert df["ret"].iloc[0] == pytest.approx(
        float(load_cache("hs300").set_index("trade_date")["close"].pct_change().loc[df["trade_date"].iloc[0]])
    )


# ------------------------------------------------------------------ 星耀异常与校验


def test_xingyao_network_error_becomes_benchmark_service_error_without_cache(tmp_path) -> None:
    fake = FakeXingYao(error=XingYaoError("NETWORK", "Connection refused"))
    with pytest.raises(BenchmarkServiceError, match="Connection refused"):
        get_benchmark("hs300", "2024-01-01", "2024-01-31", client=fake)
    assert not cache_path("hs300").exists()


def test_service_error_type_is_preserved_when_wrapping(tmp_path) -> None:
    fake = FakeXingYao(error=XingYaoError("UPSTREAM_BUSY", "上游限频"))
    with pytest.raises(BenchmarkServiceError) as excinfo:
        get_benchmark("hs300", "2024-01-01", "2024-01-31", client=fake)
    assert excinfo.value.__cause__ is not None
    assert isinstance(excinfo.value.__cause__, XingYaoError)


def test_failure_after_partial_success_raises_and_keeps_old_cache(tmp_path) -> None:
    get_benchmark("hs300", "2024-01-01", "2024-01-31", client=FakeXingYao())
    before = len(pd.read_parquet(cache_path("hs300")))

    class HalfBroken(FakeXingYao):
        def kline(self, codes, period, start=None, end=None, source="db", **kw):  # pragma: no cover - 简单桩
            if len(self.calls) >= 1:
                self.calls.append({"codes": [str(c) for c in codes], "start": start, "end": end,
                                   "period": period, "source": source})
                raise XingYaoError("INTERNAL", "第二个窗口失败")
            return super().kline(codes, period, start, end, source, **kw)

    with pytest.raises(BenchmarkServiceError, match="第二个窗口失败"):
        get_benchmark("hs300", "2024-01-01", "2025-12-31", client=HalfBroken())
    assert len(pd.read_parquet(cache_path("hs300"))) == before  # 不落半截数据


def test_empty_response_raises_benchmark_service_error(tmp_path) -> None:
    fake = FakeXingYao(rows_for=lambda codes, start, end: [])
    with pytest.raises(BenchmarkServiceError, match="无数据|空"):
        get_benchmark("hs300", "2024-01-01", "2024-01-31", client=fake)
    assert not cache_path("hs300").exists()


def test_truncated_or_row_count_mismatch_is_rejected(tmp_path) -> None:
    with pytest.raises(BenchmarkServiceError, match="truncated"):
        get_benchmark("hs300", "2024-01-01", "2024-01-31", client=FakeXingYao(truncated=True))
    assert not cache_path("hs300").exists()

    with pytest.raises(BenchmarkServiceError, match="行数"):
        get_benchmark("zz500", "2024-01-01", "2024-01-31", client=FakeXingYao(n_offset=5))
    assert not cache_path("zz500").exists()


def test_mismatched_index_code_is_rejected_no_cross_contamination(tmp_path) -> None:
    """实测教训（T2）：上游会串数据 ⇒ 返回的 code 与请求不一致就拒绝落盘。"""
    fake = FakeXingYao(override_code="000300")  # 请求 000905.SH，返回 000300
    with pytest.raises(BenchmarkServiceError, match="不匹配"):
        get_benchmark("zz500", "2024-01-01", "2024-01-31", client=fake)
    assert not cache_path("zz500").exists()


def test_non_positive_close_rows_are_dropped(tmp_path) -> None:
    target = "2024-01-10"  # 请求区间内的一天

    def rows(codes, start, end):
        out = synth_rows(codes[0], start, end)
        for row in out:
            if row["date"] == target:
                row["close"] = 0.0
        return out

    generated = synth_rows("000300", "20240101", "20240131")
    df = get_benchmark("hs300", "2024-01-01", "2024-01-31", client=FakeXingYao(rows_for=rows))
    assert (df["close"] > 0).all()
    assert len(df) == len(generated) - 1
    assert target not in {d.date().isoformat() for d in df["trade_date"]}
    cached = load_cache("hs300")
    assert cached is not None and target not in {d.date().isoformat() for d in cached["trade_date"]}


# ------------------------------------------------------------------ 日期解析


def test_normalize_date_accepts_both_formats_and_defaults_to_today() -> None:
    assert normalize_date("2024-06-28") == date(2024, 6, 28)
    assert normalize_date("20240628") == date(2024, 6, 28)
    assert normalize_date("2024-6-8") == date(2024, 6, 8)
    assert normalize_date(None) == date.today()
    assert normalize_date(date(2024, 6, 28)) == date(2024, 6, 28)


@pytest.mark.parametrize("bad", ["2024-13-99", "not-a-date", ""])
def test_normalize_date_rejects_garbage(bad: str) -> None:
    with pytest.raises(ValueError):
        normalize_date(bad)


# ------------------------------------------------------------------ market_data 优先 / 回退


def synthetic_frame() -> pd.DataFrame:
    rows = synth_rows("000300", "20240101", "20240131")
    df = pd.DataFrame({"trade_date": pd.to_datetime([r["date"] for r in rows]), "close": [r["close"] for r in rows]})
    df["ret"] = df["close"].pct_change()
    return df


def legacy_cache(cache_dir, name: str = "hs300") -> None:
    """写一份旧链路格式的缓存（trade_date/close/daily_return），用来验证回退。"""
    rows = synth_rows("000300", "20240101", "20240131")
    df = pd.DataFrame({"trade_date": pd.to_datetime([r["date"] for r in rows]), "close": [r["close"] for r in rows]})
    df["daily_return"] = df["close"].pct_change()
    cache_dir.mkdir(parents=True, exist_ok=True)
    df[["trade_date", "close", "daily_return"]].to_parquet(cache_dir / f"benchmark_{name}.parquet", index=False)


def test_fetch_benchmark_returns_prefers_benchmark_service(monkeypatch, tmp_path) -> None:
    frame = synthetic_frame()
    seen: list[tuple[str, str | None, str | None]] = []

    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.delenv("QUANTGPT_OFFLINE", raising=False)

    def fake_get_benchmark(name, start=None, end=None, client=None):
        seen.append((name, start, end))
        return frame

    monkeypatch.setattr(benchmark_service, "get_benchmark", fake_get_benchmark)
    # 旧链路的任何一步都不该被调用
    monkeypatch.setattr(market_data, "_rqdatac_init", lambda: pytest.fail("星耀成功时不该碰 rqdatac"))
    monkeypatch.setattr(market_data, "_baostock_login", lambda: pytest.fail("星耀成功时不该碰 baostock"))

    out = market_data.fetch_benchmark_returns("hs300", "2024-01-01", "2024-01-31", cache_dir=str(tmp_path / "legacy"))

    assert seen == [("hs300", "2024-01-01", "2024-01-31")]
    assert isinstance(out, pd.Series)
    assert out.name == market_data.BENCHMARK_CODES["hs300"]["name"]
    assert out.index.dtype == "datetime64[ns]"
    assert out.index.is_monotonic_increasing and out.index.is_unique
    assert not out.isna().any()  # 首行 NaN 已按旧口径 dropna
    assert out.iloc[0] == pytest.approx(float(frame["ret"].iloc[1]))


def test_fetch_benchmark_returns_maps_alias_to_canonical_name(monkeypatch, tmp_path) -> None:
    frame = synthetic_frame()
    seen: list[str] = []

    def fake_get_benchmark(name, start=None, end=None, client=None):
        seen.append(name)
        return frame

    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.delenv("QUANTGPT_OFFLINE", raising=False)
    monkeypatch.setattr(benchmark_service, "get_benchmark", fake_get_benchmark)

    out = market_data.fetch_benchmark_returns("csi500", "2024-01-01", "2024-01-31", cache_dir=str(tmp_path / "legacy"))
    assert seen == ["csi500"]
    assert out.name == market_data.BENCHMARK_CODES["csi500"]["name"] == "中证500"


def test_fetch_benchmark_returns_falls_back_to_legacy_chain(monkeypatch, tmp_path) -> None:
    legacy_cache(tmp_path / "legacy")
    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.delenv("QUANTGPT_OFFLINE", raising=False)

    def boom(name, start=None, end=None, client=None):
        raise BenchmarkServiceError("星耀不可用")

    monkeypatch.setattr(benchmark_service, "get_benchmark", boom)
    monkeypatch.setattr(market_data, "_rqdatac_init", lambda: False)
    monkeypatch.setattr(market_data, "_baostock_login", lambda: pytest.fail("缓存命中时不该联网"))

    out = market_data.fetch_benchmark_returns("hs300", "2024-01-01", "2024-01-31", cache_dir=str(tmp_path / "legacy"))
    assert out is not None
    assert out.name == market_data.BENCHMARK_CODES["hs300"]["name"]
    assert len(out) == len(synthetic_frame()) - 1


def test_fetch_benchmark_returns_unsupported_benchmark_uses_old_chain(monkeypatch, tmp_path) -> None:
    """csi2000 不在 INDEX_CODES ⇒ benchmark_service 抛错 ⇒ 走旧链路（旧行为不变）。"""
    legacy_cache(tmp_path / "legacy", "csi2000")
    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.delenv("QUANTGPT_OFFLINE", raising=False)
    monkeypatch.setattr(market_data, "_rqdatac_init", lambda: False)
    monkeypatch.setattr(market_data, "_baostock_login", lambda: pytest.fail("缓存命中时不该联网"))

    out = market_data.fetch_benchmark_returns("csi2000", "2024-01-01", "2024-01-31", cache_dir=str(tmp_path / "legacy"))
    assert out is not None
    # 未纳入星耀的名字仍按旧口径取 BENCHMARK_CODES 默认（hs300）显示名
    assert out.name == market_data.BENCHMARK_CODES["hs300"]["name"]


@pytest.mark.parametrize(
    ("name", "display"),
    [("sh000001", "上证指数"), ("sz50", "上证50")],
)
def test_fetch_benchmark_returns_routes_new_benchmarks_through_xingyao(monkeypatch, tmp_path, name, display) -> None:
    """T10：上证指数 / 上证50 基准必须走星耀基准服务，且带正确的中文显示名。"""
    frame = synthetic_frame()
    seen: list[str] = []

    def fake_get_benchmark(n, start=None, end=None, client=None):
        seen.append(n)
        return frame

    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.delenv("QUANTGPT_OFFLINE", raising=False)
    monkeypatch.setattr(benchmark_service, "get_benchmark", fake_get_benchmark)
    monkeypatch.setattr(market_data, "_rqdatac_init", lambda: pytest.fail("星耀成功时不该碰 rqdatac"))
    monkeypatch.setattr(market_data, "_baostock_login", lambda: pytest.fail("星耀成功时不该碰 baostock"))

    out = market_data.fetch_benchmark_returns(name, "2024-01-01", "2024-01-31", cache_dir=str(tmp_path / "legacy"))
    assert seen == [name]
    assert out is not None and len(out) > 0
    assert out.name == display == market_data.BENCHMARK_CODES[name]["name"]


def test_offline_mode_never_touches_the_network(monkeypatch, tmp_path) -> None:
    legacy_cache(tmp_path / "legacy")
    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.setenv("QUANTGPT_OFFLINE", "1")
    monkeypatch.setattr(benchmark_service, "get_benchmark", lambda *a, **k: pytest.fail("离线不该联网"))
    monkeypatch.setattr(market_data, "_rqdatac_init", lambda: False)
    monkeypatch.setattr(market_data, "_baostock_login", lambda: pytest.fail("缓存命中时不该联网"))

    out = market_data.fetch_benchmark_returns("hs300", "2024-01-01", "2024-01-31", cache_dir=str(tmp_path / "legacy"))
    assert out is not None and len(out) > 0


def test_cache_only_mode_never_touches_the_network(monkeypatch, tmp_path) -> None:
    legacy_cache(tmp_path / "legacy")
    monkeypatch.setattr(market_data, "CACHE_ONLY", True)
    monkeypatch.setattr(benchmark_service, "get_benchmark", lambda *a, **k: pytest.fail("缓存模式不该联网"))
    monkeypatch.setattr(market_data, "_rqdatac_init", lambda: False)

    out = market_data.fetch_benchmark_returns("hs300", "2024-01-01", "2024-01-31", cache_dir=str(tmp_path / "legacy"))
    assert out is not None and len(out) > 0


def test_benchmark_service_module_stays_out_of_the_import_graph_for_adata(monkeypatch) -> None:
    """adata 后端显式启用时仍走 adata（旧优先级不变），不引入星耀。"""
    monkeypatch.setenv("QUANTGPT_DATA_BACKEND", "adata")
    monkeypatch.setattr(market_data.adata_backend, "is_enabled", lambda: True)
    monkeypatch.setattr(
        market_data.adata_backend,
        "fetch_benchmark_returns",
        lambda name, display, start, end: pytest.approx(1.0),
    )
    monkeypatch.setattr(benchmark_service, "get_benchmark", lambda *a, **k: pytest.fail("adata 优先时不该走星耀"))
    out = market_data.fetch_benchmark_returns("hs300", "2024-01-01", "2024-01-31")
    assert out == pytest.approx(1.0)


# ------------------------------------------------------------------ 真实探针（默认 skip）


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_hs300_and_zz500_are_distinct_real_series(monkeypatch, tmp_path) -> None:
    """真实星耀：hs300 与 zz500 各自 2026-01-01→2026-12-04 序列非空，且 close 不串数据。"""
    hs = get_benchmark("hs300", "2026-01-01", "2026-12-04", client=XingYao("http://localhost:8686"))
    zz = get_benchmark("zz500", "2026-01-01", "2026-12-04", client=XingYao("http://localhost:8686"))

    assert len(hs) > 150 and len(zz) > 150
    assert list(hs.columns) == ["trade_date", "close", "ret"]
    assert hs["trade_date"].max() == pd.Timestamp("2026-12-04")
    assert zz["trade_date"].max() == pd.Timestamp("2026-12-04")
    assert (hs["close"] > 1000).all() and (zz["close"] > 1000).all()

    hs_close = float(hs.set_index("trade_date")["close"].loc[pd.Timestamp("2026-12-04")])
    zz_close = float(zz.set_index("trade_date")["close"].loc[pd.Timestamp("2026-12-04")])
    assert abs(hs_close - 4005.79) < 1.0  # 实测 2026-12-04 收盘
    assert abs(zz_close - 6415.04) < 1.0
    assert hs_close != zz_close
    assert abs(hs_close - zz_close) > 100  # 不是同一指数
    assert hs["ret"].iloc[1:].notna().all() and zz["ret"].iloc[1:].notna().all()

    logger.info(
        "[PROBE] hs300 rows=%s last=%s close=%.4f | zz500 rows=%s last=%s close=%.4f",
        len(hs), hs["trade_date"].max().date(), hs_close,
        len(zz), zz["trade_date"].max().date(), zz_close,
    )


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_second_call_hits_cache_and_writes_no_extra_request(monkeypatch, tmp_path) -> None:
    client = XingYao("http://localhost:8686")
    first = get_benchmark("csi1000", "2026-01-01", "2026-12-04", client=client)
    assert len(first) > 150 and cache_path("csi1000").exists()

    class Counting(XingYao):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.kline_calls = 0

        def kline(self, *a, **k):
            self.kline_calls += 1
            return super().kline(*a, **k)

    counting = Counting("http://localhost:8686")
    again = get_benchmark("csi1000", "2026-01-01", "2026-12-04", client=counting)
    assert counting.kline_calls == 0
    assert again.equals(first)
    logger.info("[PROBE] csi1000 rows=%s 二次调用 kline 请求数=%s", len(again), counting.kline_calls)


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_four_benchmarks_are_distinct_real_series(monkeypatch, tmp_path) -> None:
    """T10 真实探针：上证指数 + 上证50 + 沪深300 + 中证500 + 中证1000 五条基准互不相同。

    缓存重定向到 tmp_path（不碰 G:/ptrade/data）。2026-12-04 收盘值是本次实测值。
    """
    monkeypatch.setenv("QUANTGPT_BENCHMARK_XINGYAO_DIR", str(tmp_path))
    client = XingYao("http://localhost:8686")
    day = pd.Timestamp("2026-12-04")
    expected_close = {
        "sh000001": 3618.689,  # 上证指数
        "sz50": 2822.6969,     # 上证50
        "hs300": 4005.79,      # 沪深300
        "zz500": 6415.04,      # 中证500
        "csi1000": 6070.00,    # 中证1000
    }

    closes: dict[str, float] = {}
    for name, want in expected_close.items():
        df = get_benchmark(name, "2026-11-01", "2026-12-04", client=client)
        assert len(df) > 20, name
        assert df["trade_date"].max() == day
        assert (df["close"] > 1000).all()  # 指数点位量级（不是 000001.SZ 那种个股价格）
        close = float(df.set_index("trade_date")["close"].loc[day])
        assert abs(close - want) < 1.0, (name, close, want)
        closes[name] = close

    assert len(set(closes.values())) == len(expected_close)
    for a in expected_close:
        for b in expected_close:
            if a < b:
                assert abs(closes[a] - closes[b]) > 50, (a, b, closes[a], closes[b])

    # 对照基准（sh000001，显式才生效）与个股 000001.SZ 裸码相同：这里确认取到的是指数而不是平安银行
    assert closes["sh000001"] > 1000

    logger.info("[PROBE] 五基准 2026-12-04 收盘=%s", closes)


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要已回补的真实基准缓存；XY_INTEGRATION=1 才跑")
def test_integration_full_market_000985_cache_is_real_and_distinct(monkeypatch) -> None:
    """T26 真实缓存探针：读**真实数据根**的 full_market.parquet（000985.SH 中证全指）。

    断言：非空、点位是指数量级（不是 000985.SZ 南京熊猫那种十几元）、与 hs300/zz500 在
    同一交易日互不相同。这里**故意不重定向缓存目录** —— 探针验的就是回补产物本身。
    实测覆盖上限：星耀对 000985 只给 2013-01-04..2016-06-13（之后 missing），
    所以对照窗口取 2013-01-01..2016-06-13，而不是其它探针用的 2026 年。
    """
    from quantgpt.benchmark_service import cache_dir

    monkeypatch.delenv("QUANTGPT_BENCHMARK_XINGYAO_DIR", raising=False)
    assert str(cache_dir()).replace("\\", "/") == "G:/ptrade/data/benchmark_xingyao"

    fm = load_cache("full_market")
    hs = load_cache("hs300")
    zz = load_cache("zz500")
    ci = load_cache("csi1000")
    assert fm is not None and hs is not None and zz is not None and ci is not None
    frames = {"full_market": fm, "hs300": hs, "zz500": zz, "csi1000": ci}

    assert fm is not None
    assert len(fm) >= 800, f"full_market 缓存行数 {len(fm)}（应覆盖 2013-01-04..2016-06-13 ≈ 830 根）"
    assert fm["trade_date"].min() <= pd.Timestamp("2013-01-05")
    assert (fm["close"] > 1000).all(), "中证全指点位必须是指数量级（个股 000985.SZ 只有十几元）"
    assert fm[fm["close"] < 100].empty
    assert list(fm.columns) == ["trade_date", "close", "ret"]
    assert fm["ret"].iloc[1:].notna().all()

    common = pd.concat([frame[["trade_date", "close"]].assign(name=n) for n, frame in frames.items()])
    pivot = common.pivot_table(index="trade_date", columns="name", values="close")
    pivot = pivot.dropna()
    assert len(pivot) > 200, "四个基准的公共交易日太少，无法判互异性"

    diffs = (pivot["full_market"] - pivot.drop(columns=["full_market"]).abs().max(axis=1)).abs()
    assert diffs.min() > 100, f"full_market 与现有基准在某天几乎重合: {diffs.idxmin()} {float(diffs.min())}"
    assert pivot["full_market"].nunique() > 200  # 不是一条常数/占位序列

    logger.info(
        "[PROBE] full_market rows=%s %s..%s 收盘区间=%.2f..%.2f | 与 hs300/zz500/csi1000 同日最小差=%.2f",
        len(fm), fm["trade_date"].min().date(), fm["trade_date"].max().date(),
        fm["close"].min(), fm["close"].max(), float(diffs.min()),
    )
