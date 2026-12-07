"""T4 星耀基本面数据层单测（假 HTTP / 合成 compute 响应，不触网）。

覆盖: 单码 compute 请求体（只有 code、绝无 code_list）/ category·factor 透传 /
比率保持小数不乘 100 / 长表列 code,period,category,indicator,value,unit /
UPSTREAM_BUSY 指数退避（2/4/8s, max 3 次）与 BAD_REQUEST 不重试 /
pull_indicators 断点续传（中断后从断点继续、不重复拉已完成码）/ 每 N 码落盘 /
原子写失败旧缓存保留 / pull_table 请求体·schema·truncated 拒绝 /
load_indicator·latest_snapshot 读缓存（缺失返回 None）/
QUANTGPT_XINGYAO_DIR 重定向与默认根 / fundamental_data 的 QUANTGPT_FUNDUMENTAL_SOURCE 开关。

真实探针在文件末尾，标 @pytest.mark.integration，默认 skip（XY_INTEGRATION=1 才跑），
只跑 600519 单码 category=valuation 与 safety 各 1 次；上游忙/不可用 → skip 并记录原因。
"""
from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from quantgpt import fundamentals_xingyao as fx
from quantgpt.fundamentals_xingyao import (
    FundamentalsServiceError,
    indicators_path,
    financial_table_path,
    load_indicator,
    latest_snapshot,
    pull_compute,
    pull_indicators,
    pull_table,
)
from quantgpt.xingyao_client import XingYao, XingYaoError

logger = logging.getLogger(__name__)
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"


@pytest.fixture(autouse=True)
def xy_cache_dir(tmp_path, monkeypatch):
    """所有 mock 测试的星耀基本面缓存重定向到 tmp_path，不碰真实数据根。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    return tmp_path


# ------------------------------------------------------------------ 合成 compute 响应（与实测同构）


def compute_payload(
    code: str = "600519",
    *,
    categories: dict[str, Any] | None = None,
    analysis_date: str = "2026-12-05",
    partial: bool = False,
    segments: list[Any] | None = None,
) -> dict[str, Any]:
    if categories is None:
        categories = safety_categories()
    return {
        "code": code,
        "code_input": code,
        "start": 19900101,
        "end": 0,
        "partial": partial,
        "segments": segments or [],
        "result": {
            "code": f"{code}.SH",
            "analysis_date": analysis_date,
            "categories": categories,
        },
    }


def safety_categories() -> dict[str, Any]:
    return {
        "safety": {
            "name": "安全性",
            "freq": "季频",
            "latest_period": "20260930",
            "total_periods": 100,
            "latest_values": {
                "资产负债比": 0.119016,
                "资产负债率变动": -0.032915,
                "流动比率": 7.186653,
            },
            "history_limit": 2,
            "history": [
                {"period": "20241231", "资产负债比": 0.190448, "流动比率": 4.454079},
                {"period": "20250630", "资产负债比": 0.147549, "流动比率": 5.72974},
            ],
        }
    }


def valuation_categories() -> dict[str, Any]:
    return {
        "valuation": {
            "name": "估值",
            "freq": "日频",
            # 实测日频 schema 与季频不同：latest_date('YYYY-MM-DD')/total_days，
            # history period 是 'YYYY-MM-DD 00:00:00' 时间戳 —— 归一为紧凑 8 位。
            "latest_date": "2026-12-04",
            "total_days": 3380,
            "latest_values": {"市盈率": 18.45, "市净率": 6.21, "股息率": 0.0234},
            "history_limit": 1,
            "history": [{"period": "2026-12-03 00:00:00", "市盈率": 18.31, "市净率": 6.18, "股息率": 0.0231}],
        }
    }


def size_categories() -> dict[str, Any]:
    return {
        "size": {
            "name": "规模",
            "freq": "日频",
            "latest_period": "20261204",
            "total_periods": 900,
            "latest_values": {"总市值": 1.87e11, "总市值对数": 25.95},
            "history": [],
        }
    }


# ------------------------------------------------------------------ 假客户端


class FakeXingYao:
    """假星耀客户端：记录请求；可按脚本抛 UPSTREAM_BUSY / BAD_REQUEST / KeyboardInterrupt。"""

    def __init__(
        self,
        *,
        payload: dict[str, Any] | None = None,
        busy_codes: set[str] | None = None,
        busy_all: bool = False,
        busy_times: int = 0,
        bad_request: bool = False,
        interrupt_on_call: int | None = None,
        query_rows: list[dict[str, Any]] | None = None,
        truncated: bool = False,
        n_offset: int = 0,
    ) -> None:
        self.payload = payload if payload is not None else compute_payload()
        self.busy_codes = busy_codes or set()
        self.busy_all = busy_all
        self.busy_times = busy_times
        self.bad_request = bad_request
        self.interrupt_on_call = interrupt_on_call
        self.query_rows = query_rows or []
        self.truncated = truncated
        self.n_offset = n_offset
        self.calls: list[dict[str, Any]] = []
        self._call_no = 0
        self._busy_left = busy_times

    def _gate(self, code: str | None) -> None:
        self._call_no += 1
        if self.interrupt_on_call == self._call_no:
            raise KeyboardInterrupt("模拟中断")
        busy = (code is not None and code in self.busy_codes) or self.busy_all
        if busy:
            if self._busy_left > 0:
                self._busy_left -= 1
                raise XingYaoError("UPSTREAM_BUSY", "计算排队超时", 429, {"ok": False})
            if not self.busy_all:
                raise XingYaoError("UPSTREAM_BUSY", "计算排队超时", 429, {"ok": False})
            # busy_all 且排队预算耗尽 → 后续调用成功（模拟上游排空）
        if self.bad_request:
            raise XingYaoError("BAD_REQUEST", "未知 category", 400, {"ok": False})

    def post(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append({"path": path, "payload": dict(payload or {})})
        requested = str((payload or {}).get("code") or "")
        self._gate(requested)
        assert path == "/v1/compute/fundamental"
        data = copy.deepcopy(self.payload)
        data["code"] = requested  # 每个请求返回请求码自己的响应（否则不同码会互相覆盖）
        data["code_input"] = requested
        if isinstance(data.get("result"), dict):
            data["result"]["code"] = f"{requested}.SH"
        return data

    def query(self, table: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append({"path": "/v1/query", "payload": {"table": table, "params": dict(params or {})}})
        self._gate(None)
        n = len(self.query_rows) + self.n_offset
        return {"table": table, "rows": list(self.query_rows), "n": n, "truncated": self.truncated}


def recording_sleep(sleeps: list[float]):
    return lambda seconds: sleeps.append(float(seconds))


def read_indicators(period_dir: str | os.PathLike) -> pd.DataFrame:
    return pd.read_parquet(Path(period_dir) / "indicators.parquet")


# ------------------------------------------------------------------ pull_compute: 请求体与返回


def test_pull_compute_sends_single_code_only_and_passthrough_category() -> None:
    fake = FakeXingYao()
    out = pull_compute("600519", category="safety", client=fake)
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["path"] == "/v1/compute/fundamental"
    assert call["payload"] == {"code": "600519", "category": "safety"}
    assert "code_list" not in call["payload"]  # 实测: code_list 会 BAD_REQUEST，只允许单码
    assert out["result"]["categories"]["safety"]["latest_values"]["资产负债比"] == pytest.approx(0.119016)


def test_pull_compute_without_category_sends_minimal_body() -> None:
    fake = FakeXingYao()
    pull_compute("600519", client=fake)
    assert fake.calls[0]["payload"] == {"code": "600519"}


def test_pull_compute_factor_passthrough() -> None:
    fake = FakeXingYao()
    pull_compute("600519", factor="资产负债比", client=fake)
    assert fake.calls[0]["payload"] == {"code": "600519", "factor": "资产负债比"}


def test_pull_compute_rejects_unknown_category_and_bad_code() -> None:
    fake = FakeXingYao()
    with pytest.raises(FundamentalsServiceError):
        pull_compute("600519", category="not_a_category", client=fake)
    with pytest.raises(FundamentalsServiceError):
        pull_compute("SH600519", client=fake)
    with pytest.raises(FundamentalsServiceError):
        pull_compute("", client=fake)
    assert fake.calls == []  # 参数错误不发请求


# ------------------------------------------------------------------ 落盘长表、比率单位


def test_pull_compute_persists_long_table_with_exact_columns(tmp_path) -> None:
    payload = compute_payload(categories={**safety_categories(), **valuation_categories()})
    fake = FakeXingYao(payload=payload)
    pull_compute("600519", client=fake)

    path = indicators_path("20261205")  # 快照目录 = analysis_date 紧凑形式
    assert path.exists()
    df = read_indicators(tmp_path / "fundamentals" / "20261205")
    assert list(df.columns) == ["code", "period", "category", "indicator", "value", "unit"]
    # safety: latest 3 行 + history 2 行；valuation: latest 3 + history 3
    assert len(df) == 13
    # safety: latest 3 行 + history 2 期×2 指标；valuation: latest 3 + history 3
    assert set(df["category"]) == {"safety", "valuation"}
    assert set(df["code"]) == {"600519"}
    assert "20241231" in set(df["period"]) and "20260930" in set(df["period"])

    # 再次拉取同一响应：合并去重，不产生重复行
    pull_compute("600519", client=FakeXingYao(payload=payload))
    again = read_indicators(tmp_path / "fundamentals" / "20261205")
    assert len(again) == 13
    dup = again.duplicated(subset=["code", "period", "category", "indicator"])
    assert not dup.any()


def test_ratio_values_stay_decimal_never_multiplied_by_100(tmp_path) -> None:
    cats = safety_categories()
    cats["safety"]["latest_values"] = {"资产负债比": 0.519, "资产负债率变动": 0.032915}
    cats.update(size_categories())
    payload = compute_payload(categories=cats)
    pull_compute("600519", client=FakeXingYao(payload=payload))

    df = read_indicators(tmp_path / "fundamentals" / "20261205")
    ratio_row = df[(df["indicator"] == "资产负债比") & (df["period"] == "20260930")].iloc[0]
    assert ratio_row["value"] == pytest.approx(0.519)  # 不是 51.9
    assert ratio_row["unit"] == "ratio"
    assert fx.infer_unit("流动比率") == "ratio" and fx.infer_unit("资产负债比") == "ratio"
    assert fx.infer_unit("净资产收益率TTM") == "ratio"
    assert fx.infer_unit("总市值") == "元"
    assert fx.infer_unit("总市值对数") == "log"
    assert fx.infer_unit("每股盈利") == "元"
    size_row = df[df["indicator"] == "总市值"].iloc[0]
    assert size_row["value"] == pytest.approx(1.87e11)  # 金额原样存，不做缩放


def test_pull_compute_partial_segment_still_persists_available_rows(tmp_path) -> None:
    payload = compute_payload(categories=safety_categories(), partial=True, segments=[{"name": "daily", "ok": False}])
    out = pull_compute("600519", client=FakeXingYao(payload=payload))
    assert out["partial"] is True
    df = read_indicators(tmp_path / "fundamentals" / "20261205")
    assert len(df) == 7 and set(df["category"]) == {"safety"}


def test_pull_compute_skips_non_numeric_values(tmp_path) -> None:
    cats = safety_categories()
    cats["safety"]["latest_values"]["资产负债比"] = None
    pull_compute("600519", client=FakeXingYao(payload=compute_payload(categories=cats)))
    df = read_indicators(tmp_path / "fundamentals" / "20261205")
    assert "资产负债比" in set(df[df["period"] == "20241231"]["indicator"])
    assert "资产负债比" not in set(df[df["period"] == "20260930"]["indicator"])


# ------------------------------------------------------------------ 重试与退避


def test_upstream_busy_retries_with_2_4_8_backoff() -> None:
    sleeps: list[float] = []
    fake = FakeXingYao(busy_all=True, busy_times=2)  # 前 2 次忙，第 3 次成功
    out = pull_compute("600519", category="safety", client=fake, sleep=recording_sleep(sleeps))
    assert out["result"]["categories"]["safety"]
    assert len(fake.calls) == 3
    assert sleeps == [2.0, 4.0]


def test_upstream_busy_exhausts_after_3_retries_and_raises() -> None:
    sleeps: list[float] = []
    fake = FakeXingYao(busy_all=True, busy_times=99)
    with pytest.raises(FundamentalsServiceError) as excinfo:
        pull_compute("600519", category="safety", client=fake, sleep=recording_sleep(sleeps))
    assert len(fake.calls) == 4  # 首次 + 最多 3 次重试
    assert sleeps == [2.0, 4.0, 8.0]
    assert isinstance(excinfo.value.__cause__, XingYaoError)


def test_bad_request_is_not_retried() -> None:
    sleeps: list[float] = []
    fake = FakeXingYao(bad_request=True)
    with pytest.raises(FundamentalsServiceError):
        pull_compute("600519", category="safety", client=fake, sleep=recording_sleep(sleeps))
    assert len(fake.calls) == 1
    assert sleeps == []


# ------------------------------------------------------------------ pull_indicators: 断点续传与统计


def test_pull_indicators_stats_and_checkpoint_every_n(tmp_path) -> None:
    codes = ["600519", "600036", "601318", "000001"]
    fake = FakeXingYao()
    stats = pull_indicators(codes, "20261205", client=fake, checkpoint_every=2)
    assert stats == {"ok": 4, "failed": 0, "skipped": 0, "total": 4, "rows": 28, "period": "20261205"}
    df = read_indicators(tmp_path / "fundamentals" / "20261205")
    assert len(df) == 28  # 4 码 × 7 行（与 fixture 一致）
    assert set(df["code"]) == set(codes)
    state = json.loads((tmp_path / "fundamentals" / "20261205" / "state.json").read_text(encoding="utf-8"))
    assert sorted(state["done"]) == sorted(codes)
    assert len(fake.calls) == 4


def test_pull_indicators_records_failure_and_continues(tmp_path) -> None:
    codes = ["600519", "600036", "601318"]
    fake = FakeXingYao(busy_codes={"600036"})  # 该码重试耗尽后失败，其余继续
    stats = pull_indicators(codes, "20261205", client=fake, checkpoint_every=50, sleep=recording_sleep([]))
    assert stats["ok"] == 2 and stats["failed"] == 1
    assert stats["rows"] == 14
    state = json.loads((tmp_path / "fundamentals" / "20261205" / "state.json").read_text(encoding="utf-8"))
    assert sorted(state["done"]) == ["600519", "601318"]
    assert "600036" in state["failed"]


def test_pull_indicators_resume_continues_from_checkpoint(tmp_path) -> None:
    codes = ["600519", "600036", "601318", "000001"]
    # 第一次：处理完前 2 码后在第 3 码前被中断（checkpoint_every=2 已落盘）
    fake1 = FakeXingYao(interrupt_on_call=3)
    with pytest.raises(KeyboardInterrupt):
        pull_indicators(codes, "20261205", client=fake1, checkpoint_every=2)
    state1 = json.loads((tmp_path / "fundamentals" / "20261205" / "state.json").read_text(encoding="utf-8"))
    assert sorted(state1["done"]) == ["600036", "600519"]

    # 第二次：resume 必须只拉未完成的 2 码，且不重复拉已完成的
    fake2 = FakeXingYao()
    stats = pull_indicators(codes, "20261205", resume=True, client=fake2, checkpoint_every=50)
    pulled = {c["payload"]["code"] for c in fake2.calls}
    assert pulled == {"601318", "000001"}
    assert stats["ok"] == 2 and stats["skipped"] == 2 and stats["failed"] == 0
    state2 = json.loads((tmp_path / "fundamentals" / "20261205" / "state.json").read_text(encoding="utf-8"))
    assert sorted(state2["done"]) == sorted(codes)

    # 全部完成后再次 resume：不发起任何请求
    fake3 = FakeXingYao()
    stats3 = pull_indicators(codes, "20261205", client=fake3)
    assert fake3.calls == [] and stats3["skipped"] == 4 and stats3["ok"] == 0


def test_pull_indicators_resume_false_refetches_all(tmp_path) -> None:
    codes = ["600519", "600036"]
    pull_indicators(codes, "20261205", client=FakeXingYao())
    fake = FakeXingYao()
    stats = pull_indicators(codes, "20261205", resume=False, client=fake)
    assert len(fake.calls) == 2 and stats["skipped"] == 0 and stats["ok"] == 2
    df = read_indicators(tmp_path / "fundamentals" / "20261205")
    assert len(df) == 14  # 去重合并，不翻倍


def test_pull_indicators_rejects_bad_period_and_empty_codes() -> None:
    with pytest.raises(FundamentalsServiceError):
        pull_indicators(["600519"], "", client=FakeXingYao())
    with pytest.raises(FundamentalsServiceError):
        pull_indicators([], "20261205", client=FakeXingYao())


# ------------------------------------------------------------------ 原子写


def test_atomic_write_failure_keeps_old_cache_intact(tmp_path, monkeypatch) -> None:
    pull_compute("600519", client=FakeXingYao())
    path = indicators_path("20261205")
    before = pd.read_parquet(path)

    def boom(df, where):
        raise OSError("模拟写盘失败")

    monkeypatch.setattr(fx, "_write_parquet_frame", boom)
    with pytest.raises(OSError):
        pull_compute("600519", client=FakeXingYao())

    after = pd.read_parquet(path)
    assert after.equals(before)  # 旧缓存原样保留
    leftovers = [p.name for p in (tmp_path / "fundamentals" / "20261205").iterdir() if ".tmp" in p.name]
    assert leftovers == []  # 不留临时文件


# ------------------------------------------------------------------ pull_table


def test_pull_table_request_body_schema_and_path(tmp_path) -> None:
    rows = [
        {"code": "600519.SH", "date": "20251231", "netProfit": 5.4e10, "totalOperatingRevenue": 1.7e11},
        {"code": "600519.SH", "date": "20260930", "netProfit": 6.1e10, "totalOperatingRevenue": 1.9e11},
    ]
    fake = FakeXingYao(query_rows=rows)
    df = pull_table("income", ["600519"], client=fake)
    call = fake.calls[0]
    assert call["path"] == "/v1/query"
    assert call["payload"] == {"table": "income", "params": {"code_list": ["600519"]}}
    assert "begin_date" not in json.dumps(call["payload"])  # 铁律 3：不传 begin_date
    assert list(df.columns) == ["code", "date", "netProfit", "totalOperatingRevenue"]
    assert len(df) == 2
    saved = pd.read_parquet(financial_table_path("income", None))
    assert len(saved) == 2
    assert saved["netProfit"].max() == pytest.approx(6.1e10)

    # period 参数决定文件名
    df2 = pull_table("income", ["600519", "600036"], period="202612", client=FakeXingYao(query_rows=rows))
    assert financial_table_path("income", "202612").exists()
    assert len(df2) == 2


def test_pull_table_rejects_truncated_or_count_mismatch(tmp_path) -> None:
    rows = [{"code": "600519", "date": "20251231", "netProfit": 1.0}]
    fake = FakeXingYao(query_rows=rows, truncated=True)
    with pytest.raises(FundamentalsServiceError):
        pull_table("income", ["600519"], client=fake)
    assert not financial_table_path("income", None).exists()

    fake2 = FakeXingYao(query_rows=rows, n_offset=1)  # 声明 n=2, 实际 rows=1
    with pytest.raises(FundamentalsServiceError):
        pull_table("income", ["600519"], client=fake2)
    assert not financial_table_path("income", None).exists()


def test_pull_table_busy_retry_and_exhaustion(tmp_path) -> None:
    rows = [{"code": "600519", "date": "20251231", "netProfit": 1.0}]
    sleeps: list[float] = []
    fake = FakeXingYao(query_rows=rows, busy_all=True, busy_times=2)
    df = pull_table("income", ["600519"], client=fake, sleep=recording_sleep(sleeps))
    assert len(df) == 1 and sleeps == [2.0, 4.0]

    sleeps2: list[float] = []
    fake2 = FakeXingYao(query_rows=rows, busy_all=True, busy_times=99)
    with pytest.raises(FundamentalsServiceError):
        pull_table("balance_sheet", ["600519"], client=fake2, sleep=recording_sleep(sleeps2))
    assert sleeps2 == [2.0, 4.0, 8.0]
    assert not financial_table_path("balance_sheet", None).exists()


def test_pull_table_rejects_bad_args() -> None:
    with pytest.raises(FundamentalsServiceError):
        pull_table("", ["600519"], client=FakeXingYao())
    with pytest.raises(FundamentalsServiceError):
        pull_table("income", [], client=FakeXingYao())


# ------------------------------------------------------------------ 读缓存 API


def test_load_indicator_and_latest_snapshot_read_cache(tmp_path) -> None:
    pull_compute("600519", client=FakeXingYao(payload=compute_payload(categories={**safety_categories(), **valuation_categories()})))

    # 默认取最新报告期
    assert load_indicator("600519", "资产负债比") == pytest.approx(0.119016)
    # 指定报告期
    assert load_indicator("600519", "资产负债比", period="20241231") == pytest.approx(0.190448)
    # 带后缀的代码也能命中（归一为 6 位裸码）
    assert load_indicator("600519.SH", "流动比率") == pytest.approx(7.186653)
    # 缺失返回 None（不是异常、不是 0）
    assert load_indicator("600519", "不存在的指标") is None
    assert load_indicator("999999", "资产负债比") is None

    snap = latest_snapshot()
    # 快照 = 每个 (code, category, indicator) 的最新报告期行：safety 3 + valuation 3
    assert snap is not None and len(snap) == 6
    assert list(snap.columns) == ["code", "period", "category", "indicator", "value", "unit"]
    assert "600519" in set(snap["code"])


def test_load_indicator_empty_cache_returns_none(tmp_path) -> None:
    assert load_indicator("600519", "资产负债比") is None
    assert latest_snapshot() is None
    empty_dir = tmp_path / "fundamentals" / "20261205"
    empty_dir.mkdir(parents=True)
    (empty_dir / "indicators.parquet").touch()  # 空/不可读文件 → None，不抛
    assert load_indicator("600519", "资产负债比") is None
    assert latest_snapshot() is None


# ------------------------------------------------------------------ 路径与 env 覆盖


def test_env_override_redirects_and_default_root_is_data_disk(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    assert indicators_path("20261205") == tmp_path / "fundamentals" / "20261205" / "indicators.parquet"
    assert financial_table_path("income", "202612") == tmp_path / "financials" / "income" / "202612.parquet"

    monkeypatch.delenv("QUANTGPT_XINGYAO_DIR", raising=False)
    root = Path(r"G:/ptrade/data/xingyao")
    if root.parent.exists():  # 真实机器：默认必须落在统一数据根，不是仓库内 data/
        assert fx.fundamentals_dir() == root / "fundamentals"
        assert fx.financials_dir() == root / "financials"


# ------------------------------------------------------------------ fundamental_data 开关（默认关）


def _market_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "stock_code": ["sh.600519", "sh.600519", "sh.600519"],
            "trade_date": pd.to_datetime(["2025-01-10", "2026-10-05", "2026-12-04"]),
            "close": [1700.0, 1650.0, 1600.0],
        }
    )


def test_fundamental_data_default_off_does_not_touch_xingyao(monkeypatch) -> None:
    from quantgpt import fundamental_data

    monkeypatch.setattr(fundamental_data, "_fundamentals_source", fundamental_data._legacy_fundamentals_source)
    monkeypatch.delenv("QUANTGPT_FUNDAMENTAL_SOURCE", raising=False)
    monkeypatch.setattr(
        fx, "latest_snapshot", lambda: pytest.fail("默认关闭时不该读星耀缓存")
    )
    monkeypatch.setattr(fundamental_data, "enrich_with_fundamentals_rq", lambda *a, **k: None)
    # 隔离真实 baostock（本测试只验证开关门控，不测 baostock 网络）
    monkeypatch.setattr(
        fundamental_data.FundamentalDataFetcher, "fetch_fundamentals", lambda self, *a, **k: None
    )
    out = fundamental_data.enrich_market_data(_market_df(), {"debt_ratio"}, ["sh.600519"], "2025-01-01", "2026-12-01")
    assert "debt_ratio" not in out.columns  # 原逻辑：没有数据源就不加列
    assert list(out.columns) == ["stock_code", "trade_date", "close"]


def test_fundamental_data_switch_reads_xingyao_cache(monkeypatch, tmp_path) -> None:
    from quantgpt import fundamental_data

    pull_compute("600519", client=FakeXingYao(payload=compute_payload(categories={**safety_categories(), **valuation_categories()})))
    monkeypatch.setattr(fundamental_data, "_fundamentals_source", fundamental_data._legacy_fundamentals_source)
    monkeypatch.setenv("QUANTGPT_FUNDAMENTAL_SOURCE", "xingyao")
    out = fundamental_data.enrich_market_data(_market_df(), {"debt_ratio", "pe"}, ["sh.600519"], "2025-01-01", "2026-12-01")

    assert "debt_ratio" in out.columns and "pe" in out.columns
    # 季频指标按报告期 backward 对齐（无前视 pub_date，只有报告期 → 存在公告滞后风险，见模块注释）
    row = out[out["trade_date"] == pd.Timestamp("2026-10-05")].iloc[0]
    assert row["debt_ratio"] == pytest.approx(0.119016)  # 20260930 期
    assert out[out["trade_date"] == pd.Timestamp("2025-01-10")].iloc[0]["debt_ratio"] == pytest.approx(0.190448)  # 20241231 期
    # 日频估值只在有数据日的日期对齐，之前为 NaN
    assert pd.isna(out[out["trade_date"] == pd.Timestamp("2025-01-10")].iloc[0]["pe"])
    assert out[out["trade_date"] == pd.Timestamp("2026-12-04")].iloc[0]["pe"] == pytest.approx(18.45)


# ------------------------------------------------------------------ 真实探针（默认 skip；只跑单码小请求）


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_real_safety_probe_600519(monkeypatch) -> None:
    """真实星耀：600519 category=safety 一次；落真实数据根并读回。上游忙 → skip 记录原因。"""
    monkeypatch.delenv("QUANTGPT_XINGYAO_DIR", raising=False)
    try:
        out = pull_compute("600519", category="safety")
    except FundamentalsServiceError as exc:
        pytest.skip(f"上游不可用/繁忙: {exc}")
    cats = out["result"]["categories"]
    assert "safety" in cats
    ratio = load_indicator("600519", "资产负债比")
    assert ratio is not None and 0.0 < ratio < 1.0  # 小数口径（11.9% → 0.119）
    logger.info("[PROBE] safety latest=%s 资产负债比=%s 落盘=%s",
                cats["safety"].get("latest_period"), ratio, indicators_path(_probe_period(out)))


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_real_valuation_probe_600519(monkeypatch) -> None:
    """真实星耀：600519 category=valuation 一次；市盈率/市净率可读到有限值。上游忙 → skip。"""
    monkeypatch.delenv("QUANTGPT_XINGYAO_DIR", raising=False)
    try:
        out = pull_compute("600519", category="valuation")
    except FundamentalsServiceError as exc:
        pytest.skip(f"上游不可用/繁忙: {exc}")
    pe = load_indicator("600519", "市盈率")
    pb = load_indicator("600519", "市净率")
    assert pe is not None and pe > 0.0
    assert pb is not None and pb > 0.0
    logger.info("[PROBE] valuation 市盈率=%s 市净率=%s 落盘=%s", pe, pb, indicators_path(_probe_period(out)))


def _probe_period(payload: dict[str, Any]) -> str:
    return str(payload["result"]["analysis_date"]).replace("-", "")
