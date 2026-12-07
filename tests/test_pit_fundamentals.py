"""T15 单测：本地 PIT 面板接入回测引擎（全 mock，不触网，不碰真实数据根）。

覆盖：
- 字段映射：roe→roe_ttm / roa→roa_ttm / 其余按面板指标名直连；引擎字段逐个有明确结论
- PIT 对齐：值在 ANN_DATE 的下一交易日才出现；公告日当天与之前仍是上一期（无未来函数）
- 覆盖率：默认 lenient（低覆盖期次照样供，缺值保持 NaN）；QUANTGPT_PIT_COVERAGE_POLICY=strict
  复现旧口径（60% 阈值 + meta usable 整期剔除），这批回归保护在 strict 模式下跑
- 缺失字段：中英双语错误文案，点名字段与原因（不再是「内部错误」）
- 取源顺序：QUANTGPT_FUNDAMENTALS_SOURCE=pit|baostock|auto（默认 auto = PIT 优先，
  不可用才回退 baostock；pit 模式绝不碰 baostock；两者都不行 → 明确报错带原因）
- 口径保护：PIT 已供字段不被 baostock 回退覆盖（TTM 不被 roeAvg 顶掉）
- 面板缓存：同一文件只读一次，文件变了才重读

真实面板探针：tests/test_pit_fundamentals_real_probe.py（INTEGRATION=1 才跑）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import pytest

from quantgpt import fundamental_data, pit_fundamentals
from quantgpt import fundamental_history as fh
from quantgpt.baostock_guard import BaostockBlocked
from quantgpt.fundamental_data import ALL_FUNDAMENTAL_NAMES, enrich_market_data
from quantgpt.pit_fundamentals import (
    COVERAGE_THRESHOLD,
    FundamentalDataUnavailable,
    _reason,
    build_wide_frame,
    enrich_market_data_pit,
    load_panel,
    panel_cache_stats,
    panel_status,
    resolve_indicator,
    unavailable_message,
)

CODES = ("600000", "600001", "600002", "600003")
# (report_period, ann_date, effective trade_date = ANN_DATE 的下一交易日)
# 2024-01-19(周五) 公告 → 2024-01-22(周一) 生效；2024-04-26(周五) 公告 → 2024-04-29(周一) 生效
P1 = ("20231231", "20240119", 20240122)
P2 = ("20240331", "20240426", 20240429)
START, END = "2024-01-01", "2024-05-31"
UNIVERSE = ["sh.600000", "600001.SH"]  # 两种代码写法都要能对上面板的 6 位裸码


# ─── 夹具 ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def xy_root(tmp_path, monkeypatch):
    """所有 mock 测试重定向星耀数据根到 tmp_path，并清进程内面板缓存。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    monkeypatch.delenv("QUANTGPT_FUNDAMENTALS_SOURCE", raising=False)
    monkeypatch.delenv("QUANTGPT_FUNDAMENTAL_SOURCE", raising=False)
    # 这套夹具只有 4 只票：默认的「有效样本 <5 就剔期」会把每一期都剔掉（真实面板每期是几千只，
    # 走不到这条）。这里把样本下限降到 1，让 PIT 对齐 / 缓存 / 数据源测试照旧可跑；
    # 样本下限本身由 tests/test_pit_coverage_policy.py 用 100 码夹具双向验证。
    monkeypatch.setattr(fh, "PIT_MIN_VALID_SAMPLES", 1)
    pit_fundamentals.clear_panel_cache()
    yield tmp_path
    pit_fundamentals.clear_panel_cache()


def _rows(indicator: str, period: tuple[str, str, int], values: dict[str, float]) -> list[dict]:
    """一条 (指标, 报告期) 的面板记录：四个代码都有行，缺值的行 value=NaN（分母照算）。"""
    report_period, ann_date, effective = period
    return [
        {
            "code": code,
            "trade_date": effective,
            "indicator": indicator,
            "value": float(values[code]) if code in values else float("nan"),
            "ann_date": int(ann_date),
            "report_period": report_period,
        }
        for code in CODES
    ]


def mock_rows(include_roa: bool = True) -> list[dict]:
    rows = []
    rows += _rows("roe_ttm", P1, dict(zip(CODES, [0.11, 0.12, 0.13, 0.14])))
    rows += _rows("roe_ttm", P2, dict(zip(CODES, [0.20, 0.21, 0.22, 0.23])))
    if include_roa:
        rows += _rows("roa_ttm", P1, dict(zip(CODES, [0.08, 0.09, 0.10, 0.11])))
    rows += _rows("debt_ratio", P1, dict(zip(CODES, [0.41, 0.42, 0.43, 0.44])))
    # 毛利率只有两只票有值 → 覆盖率 0.5 < 60% ⇒ 该期次不可用
    rows += _rows("gross_margin", P1, {"600000": 0.60, "600001": 0.61})
    return rows


def write_panel(root: Path, rows: list[dict], meta: dict | None = None) -> Path:
    pit = root / "fundamentals_pit"
    pit.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(rows, columns=list(pit_fundamentals.PANEL_COLUMNS))
    path = pit / "panel.parquet"
    frame.to_parquet(path, index=False)
    if meta is not None:
        (pit / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    pit_fundamentals.clear_panel_cache()
    return path


def market_frame(dates: list[str] | None = None) -> pd.DataFrame:
    days = dates or [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-15", "2024-05-10")]
    return pd.DataFrame(
        {
            "stock_code": [UNIVERSE[0]] * len(days) + [UNIVERSE[1]] * len(days),
            "trade_date": pd.to_datetime(days * 2),
            "close": [10.0] * len(days) + [20.0] * len(days),
        }
    )


def row_for(out: pd.DataFrame, code: str, date: str) -> pd.Series:
    hit = out[(out["stock_code"] == code) & (out["trade_date"] == pd.Timestamp(date))]
    assert len(hit) == 1, f"{code}@{date} 行数={len(hit)}"
    return hit.iloc[0]


def stub_rq(monkeypatch, result: pd.DataFrame | None = None):
    monkeypatch.setattr(fundamental_data, "enrich_with_fundamentals_rq", lambda *a, **k: result)


def stub_baostock(monkeypatch, quarterly: pd.DataFrame | None = None, error: Exception | None = None):
    """把 baostock 拉数换成可控桩，顺便记录它被调用了几次。"""
    calls: list[dict] = []

    def fake_fetch(self, stock_codes, start_date, end_date, needed_vars):
        calls.append({"codes": list(stock_codes), "vars": sorted(needed_vars)})
        if error is not None:
            raise error
        return quarterly

    monkeypatch.setattr(fundamental_data.FundamentalDataFetcher, "fetch_fundamentals", fake_fetch)
    return calls


# ─── 面板可用性 ────────────────────────────────────────────────────


def test_panel_status_reports_missing_panel(xy_root) -> None:
    status = panel_status()
    assert status["available"] is False
    assert status["reason_code"] == "panel_missing"
    assert "PIT 面板未就绪" in status["reason"]
    assert "panel" in status["reason_en"]
    assert status["path"].endswith("panel.parquet")


def test_panel_status_reports_ready_panel(xy_root) -> None:
    write_panel(xy_root, mock_rows())
    status = panel_status()
    assert status["available"] is True
    assert status["rows"] == len(mock_rows())
    assert "roe_ttm" in status["indicators"]


# ─── 字段映射 ──────────────────────────────────────────────────────


def test_field_mapping_prefers_panel_indicator_names() -> None:
    assert resolve_indicator("roe")["indicator"] == "roe_ttm"
    assert resolve_indicator("roa")["indicator"] == "roa_ttm"
    assert resolve_indicator("gp_margin")["indicator"] == "gross_margin"
    assert resolve_indicator("np_margin")["indicator"] == "net_margin"
    assert resolve_indicator("inv_turnover")["indicator"] == "inventory_turnover_ttm"
    assert resolve_indicator("cfo_to_np")["indicator"] == "ocf_to_netprofit"
    # 同名指标直接匹配
    assert resolve_indicator("debt_ratio")["indicator"] == "debt_ratio"
    # 面板没有的口径不得被近似换算出来（合并层派生的字段也不向面板要口径）
    for name in ("pb", "ps", "pe", "float_share", "dividend_yield"):
        assert resolve_indicator(name)["indicator"] is None
    assert resolve_indicator("made_up_field")["indicator"] is None


def test_stage_b_absolutes_and_dupont_fields_now_map() -> None:
    """T28 阶段 B/C：这些口径已经落进面板指标，别名表里不再有「面板不供」。"""
    expected = {
        "net_profit": "net_profit_ttm",
        "revenue": "revenue_ttm",
        "equity": "equity",
        "assets": "assets",
        "total_share": "total_share",
        "nav": "nav",
        "equity_multiplier": "equity_multiplier",
        "dupont_roe": "dupont_roe",
        "dupont_asset_turn": "dupont_asset_turn",
        "yoy_asset": "yoy_asset",
        "yoy_equity": "yoy_equity",
    }
    for name, indicator in expected.items():
        resolved = resolve_indicator(name)
        assert resolved["indicator"] == indicator, resolved
        assert resolved["reason_code"] in ("direct", "mapped"), resolved
        assert resolved["indicator"] in fh.INDICATORS, f"{name} 映射到了不存在的面板指标"
    # 空元组（「面板明确不供」）全部消失：别名表要么给真映射，要么这个字段根本不在表里
    assert all(v for v in pit_fundamentals.PIT_INDICATOR_ALIASES.values()), pit_fundamentals.PIT_INDICATOR_ALIASES
    for name in ("ps", "pe", "pb", "float_share", "dividend_yield"):
        assert name not in pit_fundamentals.PIT_INDICATOR_ALIASES, f"{name} 是合并层派生，不该留在 PIT 别名表里"


def test_every_engine_field_has_an_explicit_pit_decision() -> None:
    """每个引擎字段都要有明确结论：映射到存在的面板指标，或明确「无对应口径」。"""
    for name in sorted(ALL_FUNDAMENTAL_NAMES):
        resolved = resolve_indicator(name)
        assert resolved["field"] == name
        if resolved["indicator"] is not None:
            assert resolved["indicator"] in fh.INDICATORS, f"{name} 映射到了不存在的面板指标"
        else:
            assert resolved["reason"], f"{name} 不可用时必须给原因"


# ─── PIT 对齐（无未来函数） ────────────────────────────────────────


def test_ann_date_alignment_has_no_lookahead(xy_root) -> None:
    write_panel(xy_root, mock_rows())
    out, missing = enrich_market_data_pit(
        market_frame(), {"roe", "debt_ratio"}, UNIVERSE, START, END
    )
    assert {m["field"] for m in missing} == set()

    # 第一份公告生效前：没有值（不提前用未来数据）
    before = out[(out["stock_code"] == UNIVERSE[0]) & (out["trade_date"] < pd.Timestamp("2024-01-22"))]
    assert len(before) > 0 and before["roe"].isna().all()

    # 生效当日开始有值，并一直沿用到下一份公告的**公告日当天**（含公告日）
    first = out[(out["stock_code"] == UNIVERSE[0]) & (out["trade_date"] >= pd.Timestamp("2024-01-22"))
                & (out["trade_date"] <= pd.Timestamp("2024-04-26"))]
    assert len(first) > 0
    assert first["roe"].notna().all()
    assert first["roe"].unique() == pytest.approx(0.11)
    # 公告日（2024-04-26）与前一天都还是上一期值
    assert row_for(out, UNIVERSE[0], "2024-04-25")["roe"] == pytest.approx(0.11)
    assert row_for(out, UNIVERSE[0], "2024-04-26")["roe"] == pytest.approx(0.11)

    # 公告日的下一交易日才换到新期次
    assert row_for(out, UNIVERSE[0], "2024-04-29")["roe"] == pytest.approx(0.20)
    after = out[(out["stock_code"] == UNIVERSE[0]) & (out["trade_date"] >= pd.Timestamp("2024-04-29"))]
    assert after["roe"].unique() == pytest.approx(0.20)

    # 两只票各自的值互不串（按 code 对齐）
    assert row_for(out, UNIVERSE[1], "2024-02-01")["roe"] == pytest.approx(0.12)
    assert row_for(out, UNIVERSE[1], "2024-05-01")["roe"] == pytest.approx(0.21)

    # 时点值字段同样按公告生效（公告日当天仍没有值，下一交易日才有）
    assert pd.isna(row_for(out, UNIVERSE[0], "2024-01-19")["debt_ratio"])
    assert row_for(out, UNIVERSE[0], "2024-01-22")["debt_ratio"] == pytest.approx(0.41)


def test_market_df_columns_and_shape_preserved(xy_root) -> None:
    write_panel(xy_root, mock_rows())
    src = market_frame()
    out, _ = enrich_market_data_pit(src, {"roe"}, UNIVERSE, START, END)
    assert len(out) == len(src)
    assert "code" not in out.columns and "_code6" not in out.columns
    assert src["trade_date"].dtype == out["trade_date"].dtype
    assert out["roe"].dtype == "float64"


# ─── 覆盖率阈值 60% ────────────────────────────────────────────────


def test_coverage_threshold_drops_low_coverage_field(xy_root, monkeypatch) -> None:
    assert COVERAGE_THRESHOLD == 0.6
    monkeypatch.setenv("QUANTGPT_PIT_COVERAGE_POLICY", fh.COVERAGE_POLICY_STRICT)  # 旧口径回归保护
    write_panel(xy_root, mock_rows())
    out, missing = enrich_market_data_pit(
        market_frame(), {"roe", "gp_margin"}, UNIVERSE, START, END
    )
    assert "gp_margin" not in out.columns
    assert {m["field"] for m in missing} == {"gp_margin"}
    entry = next(m for m in missing if m["field"] == "gp_margin")
    assert entry["indicator"] == "gross_margin"
    assert entry["reason_code"] == "low_coverage"
    assert "覆盖率" in entry["reason"] and "60" in entry["reason"]

    _, cov = build_wide_frame({"gp_margin"}, UNIVERSE, START, END)
    periods = next(m for m in cov if m["field"] == "gp_margin")["coverage"]["periods"]
    assert periods[P1[0]]["coverage"] == pytest.approx(0.5)
    assert periods[P1[0]]["usable"] is False


def test_meta_usable_flag_overrides_local_estimate(xy_root, monkeypatch) -> None:
    """meta.json 说这个报告期不可用时，strict 模式必须丢掉它（分母口径由 build_pit_panel 统一定义）。"""
    monkeypatch.setenv("QUANTGPT_PIT_COVERAGE_POLICY", fh.COVERAGE_POLICY_STRICT)  # 旧口径回归保护
    meta = {"indicators": {"roe_ttm": {"periods": {P1[0]: {"coverage": 0.99, "usable": True},
                                                    P2[0]: {"coverage": 0.30, "usable": False}}}}}
    write_panel(xy_root, mock_rows(), meta=meta)
    out, _ = enrich_market_data_pit(market_frame(), {"roe"}, UNIVERSE, START, END)
    assert row_for(out, UNIVERSE[0], "2024-04-29")["roe"] == pytest.approx(0.11)
    assert row_for(out, UNIVERSE[0], "2024-05-10")["roe"] == pytest.approx(0.11)

    meta2 = {"indicators": {"gross_margin": {"periods": {P1[0]: {"coverage": 0.95, "usable": True}}}}}
    write_panel(xy_root, mock_rows(), meta=meta2)
    out, missing = enrich_market_data_pit(market_frame(), {"gp_margin"}, UNIVERSE, START, END)
    assert {m["field"] for m in missing} == set()
    assert row_for(out, UNIVERSE[0], "2024-01-22")["gp_margin"] == pytest.approx(0.60)


def test_indicator_absent_from_panel_is_reported_not_silently_nan(xy_root) -> None:
    rows = [r for r in mock_rows(include_roa=False) if r["indicator"] != "roa_ttm"]
    write_panel(xy_root, rows)
    out, missing = enrich_market_data_pit(market_frame(), {"roe", "roa"}, UNIVERSE, START, END)
    assert "roe" in out.columns and "roa" not in out.columns
    entry = next(m for m in missing if m["field"] == "roa")
    assert entry["indicator"] == "roa_ttm"
    assert entry["reason_code"] == "indicator_absent"
    assert "roa_ttm" in entry["reason"]


# ─── 错误文案（API/日志可读） ──────────────────────────────────────


def test_unavailable_message_is_bilingual_and_specific(xy_root, monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_PIT_COVERAGE_POLICY", fh.COVERAGE_POLICY_STRICT)  # 旧口径：低覆盖→不可用
    write_panel(xy_root, mock_rows())
    stub_rq(monkeypatch)
    stub_baostock(monkeypatch)
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "pit")
    with pytest.raises(FundamentalDataUnavailable) as exc:
        enrich_market_data(market_frame(), {"gp_margin"}, UNIVERSE, START, END)
    text = str(exc.value)
    assert "基本面字段不可用" in text
    assert "gp_margin" in text
    assert "覆盖率" in text
    assert "Fundamental data unavailable" in text
    assert "coverage" in text
    assert "内部错误" not in text
    assert exc.value.fields == ("gp_margin",)


def test_missing_panel_error_names_the_rebuild_state(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fundamental_data, "_fundamentals_source", fundamental_data._legacy_fundamentals_source)
    stub_rq(monkeypatch)
    stub_baostock(monkeypatch, error=BaostockBlocked("baostock 本地冻结中（模拟官方黑名单），剩余 1h30m，冻结截止 2026-12-05 22:37:25"))
    with pytest.raises(FundamentalDataUnavailable) as exc:
        enrich_market_data(market_frame(), {"roe"}, UNIVERSE, START, END)
    text = str(exc.value)
    assert "基本面字段不可用" in text and "roe" in text
    assert "PIT 面板未就绪" in text
    assert "baostock" in text and "冻结" in text
    assert "[EN]" in text and "fundamental" in text.lower()
    assert "内部错误" not in text
    assert exc.value.fields == ("roe",)


# ─── 取源顺序（pit / baostock / auto） ────────────────────────────


def test_auto_prefers_pit_and_never_touches_baostock(xy_root, monkeypatch) -> None:
    write_panel(xy_root, mock_rows())
    stub_rq(monkeypatch)
    calls = stub_baostock(monkeypatch, error=AssertionError("auto+PIT 可用时不该碰 baostock"))
    out = enrich_market_data(market_frame(), {"roe"}, UNIVERSE, START, END)
    assert calls == []
    assert row_for(out, UNIVERSE[0], "2024-04-29")["roe"] == pytest.approx(0.20)


def test_auto_falls_back_to_baostock_when_panel_missing(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fundamental_data, "_fundamentals_source", fundamental_data._legacy_fundamentals_source)
    stub_rq(monkeypatch)
    quarterly = pd.DataFrame({
        "stock_code": [UNIVERSE[0], UNIVERSE[1]],
        "pub_date": pd.to_datetime(["2024-01-19", "2024-01-19"]),
        "roe": [0.05, 0.06],
    })
    calls = stub_baostock(monkeypatch, quarterly=quarterly)
    out = enrich_market_data(market_frame(), {"roe"}, UNIVERSE, START, END)
    assert calls and calls[0]["vars"] == ["roe"]
    assert row_for(out, UNIVERSE[0], "2024-01-19")["roe"] == pytest.approx(0.05)
    assert pd.isna(row_for(out, UNIVERSE[0], "2024-01-18")["roe"])


def test_pit_mode_does_not_call_baostock_even_when_unavailable(xy_root, monkeypatch) -> None:
    stub_rq(monkeypatch)
    calls = stub_baostock(monkeypatch, error=AssertionError("pit 模式不该联网"))
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "pit")
    with pytest.raises(FundamentalDataUnavailable):
        enrich_market_data(market_frame(), {"roe"}, UNIVERSE, START, END)
    assert calls == []


def test_baostock_mode_skips_pit_even_when_panel_is_ready(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fundamental_data, "_fundamentals_source", fundamental_data._legacy_fundamentals_source)
    write_panel(xy_root, mock_rows())
    stub_rq(monkeypatch)
    quarterly = pd.DataFrame({
        "stock_code": [UNIVERSE[0]],
        "pub_date": pd.to_datetime(["2024-01-19"]),
        "roe": [0.05],
    })
    calls = stub_baostock(monkeypatch, quarterly=quarterly)
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "baostock")
    out = enrich_market_data(market_frame(), {"roe"}, UNIVERSE, START, END)
    assert calls
    assert row_for(out, UNIVERSE[0], "2024-04-29")["roe"] == pytest.approx(0.05)


def test_unknown_source_value_falls_back_to_auto(xy_root, monkeypatch) -> None:
    write_panel(xy_root, mock_rows())
    stub_rq(monkeypatch)
    calls = stub_baostock(monkeypatch, error=AssertionError("auto 且 PIT 可用时不该碰 baostock"))
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "everything")
    out = enrich_market_data(market_frame(), {"roe"}, UNIVERSE, START, END)
    assert calls == []
    assert row_for(out, UNIVERSE[0], "2024-04-29")["roe"] == pytest.approx(0.20)


# ─── 口径保护：回退不得覆盖 PIT 已供字段 ──────────────────────────


def test_baostock_fallback_does_not_overwrite_pit_supplied_field(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fundamental_data, "_fundamentals_source", fundamental_data._legacy_fundamentals_source)
    """roe 走 PIT（TTM），pb 只能走 baostock：混合请求里 roe 不能被 baostock 的 roeAvg 顶掉。"""
    write_panel(xy_root, mock_rows())
    stub_rq(monkeypatch)
    quarterly = pd.DataFrame({
        "stock_code": [UNIVERSE[0]] * 2 + [UNIVERSE[1]] * 2,
        "pub_date": pd.to_datetime(["2024-01-19"] * 4),
        "roe": [0.05, 0.05, 0.06, 0.06],
        "net_profit": [1e9, 1e9, 2e9, 2e9],
        "total_share": [1e9, 1e9, 2e9, 2e9],
    })
    stub_baostock(monkeypatch, quarterly=quarterly)
    out = enrich_market_data(market_frame(), {"roe", "pb"}, UNIVERSE, START, END)
    assert "pb" in out.columns
    row = row_for(out, UNIVERSE[0], "2024-04-29")
    assert row["roe"] == pytest.approx(0.20), "PIT 的 TTM 口径必须保住"
    assert pd.notna(row["pb"])


def test_baostock_blocked_is_reported_for_the_fields_it_blocks(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fundamental_data, "_fundamentals_source", fundamental_data._legacy_fundamentals_source)
    """PIT 能供 roe，pb 只能 baostock 且被冻结：报错只点名 pb，并给两个源的状态。"""
    write_panel(xy_root, mock_rows())
    stub_rq(monkeypatch)
    stub_baostock(monkeypatch, error=BaostockBlocked("baostock 本地冻结中（模拟官方黑名单），剩余 1h，冻结截止 2026-12-05 22:37:25"))
    with pytest.raises(FundamentalDataUnavailable) as exc:
        enrich_market_data(market_frame(), {"roe", "pb"}, UNIVERSE, START, END)
    assert exc.value.fields == ("pb",)
    text = str(exc.value)
    assert "pb" in text and "冻结" in text
    assert "roe" not in text.split("\n")[0]


# ─── 面板缓存 ──────────────────────────────────────────────────────


def test_panel_is_cached_until_the_file_changes(xy_root) -> None:
    path = write_panel(xy_root, mock_rows())
    before = panel_cache_stats()["disk_reads"]
    first = load_panel()
    second = load_panel()
    assert first is second
    assert panel_cache_stats()["disk_reads"] - before == 1
    assert panel_cache_stats()["cache_hits"] >= 1

    rows = mock_rows() + _rows("roe_ttm", P2, dict(zip(CODES, [0.30, 0.31, 0.32, 0.33])))
    pd.DataFrame(rows, columns=list(pit_fundamentals.PANEL_COLUMNS)).to_parquet(path, index=False)
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000_000))
    third = load_panel()
    assert third is not first
    assert len(third) == len(rows)
    assert panel_cache_stats()["disk_reads"] - before == 2


def test_build_wide_frame_only_returns_requested_fields(xy_root) -> None:
    write_panel(xy_root, mock_rows())
    wide, missing = build_wide_frame({"roe"}, UNIVERSE, START, END)
    assert {m["field"] for m in missing} == set()
    assert wide is not None
    assert [c for c in wide.columns if c not in ("code", "trade_date")] == ["roe"]
    # 宽表只带请求股票池的行（覆盖率判定才是全市场口径，见 coverage 测试）
    assert set(wide["code"]) == {CODES[0], CODES[1]}


# ─── 用户可见的错误文案（任务面 + API 面） ─────────────────────────


def _fake_market(start: str, end: str) -> pd.DataFrame:
    days = pd.bdate_range(start, end)
    return pd.DataFrame({
        "trade_date": days,
        "stock_code": ["sh.600000"] * len(days),
        "open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0,
        "volume": 1000, "amount": 10000.0, "pct_change": 0.0,
    })


def test_task_error_text_is_readable_not_internal_error(xy_root, monkeypatch) -> None:
    """任务失败时写进 task["error"] 的必须是「基本面字段不可用：roe（PIT 面板未就绪…）」，
    不是「回测过程中发生内部错误」——这就是 9e8b221f0b1b 用户实际看到的那句话。"""
    import time as _time

    from quantgpt import market_data
    from quantgpt.routes import backtest_tasks as bt
    from quantgpt.task_store import tasks

    def reject_live_market(*args, **kwargs):
        pytest.fail("PIT error-path test must not query live market data")

    monkeypatch.setattr(market_data, "get_universe", reject_live_market)
    monkeypatch.setattr(market_data.MarketDataFetcher, "fetch_stocks", reject_live_market)

    def fake_market(universe, start_date, end_date, *, rolling):
        assert (universe, rolling) == ("hs300", True)
        return _fake_market(start_date, end_date), ["sh.600000"]

    monkeypatch.setenv("QUANTGPT_LLM_INTERPRET", "off")
    monkeypatch.setattr(bt, "get_llm_api_key", lambda: None)
    monkeypatch.setattr(bt, "fetch_universe_market_data", fake_market)
    monkeypatch.setattr(bt, "persist_task_to_db", lambda *a, **k: None)
    stub_rq(monkeypatch)
    stub_baostock(monkeypatch, error=BaostockBlocked(
        "baostock 本地冻结中（模拟官方黑名单），剩余 1h，冻结截止 2026-12-05 22:37:25"))

    task_id = "t15-mock-task"
    tasks[task_id] = {
        "task_id": task_id, "user_id": "u1", "status": "pending", "cancelled": False,
        "params": {"prompt": "rank(ts_delta(roe, 60))"}, "created_at": _time.time(), "is_guest": True,
    }
    req = bt.AutoBacktestRequest(
        prompt="rank(ts_delta(roe, 60))", universe="hs300",
        start_date="2023-01-01", end_date="2024-12-31", n_groups=5, holding_period=5,
        benchmark="sh000001", session_id=None, neutralize_industry=False, neutralize_cap=False,
        universe_date=None, rebalance_anchor=None, lang="zh",
    )
    try:
        bt._run_backtest_task(task_id, req, "u1")
        task = tasks.pop(task_id)
    finally:
        tasks.pop(task_id, None)
    assert task["status"] == "failed"
    error = task["error"]
    assert "内部错误" not in error
    assert "基本面字段不可用" in error and "roe" in error
    assert "PIT 面板未就绪" in error
    assert "冻结" not in error
    assert "[EN]" in error


@pytest.mark.asyncio
async def test_api_maps_fundamental_unavailable_to_422() -> None:
    """同步路由里的基本面不可用必须是 422 + 结构化文案，不是 500「内部错误」。"""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from quantgpt.api_server import fundamental_data_unavailable_handler

    message = unavailable_message({"roe"}, pit=_reason("indicator_absent", "指标 roe_ttm", "indicator roe_ttm"))
    probe = FastAPI()
    probe.add_exception_handler(FundamentalDataUnavailable, fundamental_data_unavailable_handler)

    @probe.get("/probe")
    async def _probe_route():
        raise FundamentalDataUnavailable(message, fields=["roe"], details={"kind": "mock"})

    async with AsyncClient(transport=ASGITransport(app=probe), base_url="http://test") as client:
        resp = await client.get("/probe")
    assert resp.status_code == 422
    body = resp.json()
    assert body["error_code"] == "fundamental_data_unavailable"
    assert body["fields"] == ["roe"]
    assert "基本面字段不可用" in body["message"]
    assert "内部错误" not in body["message"]
