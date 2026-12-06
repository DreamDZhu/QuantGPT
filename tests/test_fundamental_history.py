"""T4b 财报驱动因子层单测（全 mock HTTP，不触网）。

覆盖: 真实 schema 夹具固化（income/balance_sheet/cash_flow/dividend 列名与
REPORTING_PERIOD/ANN_DATE 字段）/ pull_statements 分批·重试(退避)·断点续传·原子写·
行数·必填列·公告日格式校验·truncated 拒绝·部分批次失败 /
derive_indicators 手工小样本算例(≥20 指标公式)·缺失保留 NaN 不填 0·金融行业标记 /
build_pit_panel ANN_DATE+1 交易日生效（公告前无值/公告当日无效）·同一报告期取最早公告·
覆盖率 <60% 标不可用·meta 落盘 / load_factor 剔除不可用季度·universe·日期过滤。

真实探针在文件末尾，@pytest.mark.integration + skipif(XY_INTEGRATION!=1)，
只跑 600519 单码单季窗口（20240401-20240430 公告区间）。
"""
from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any

import pandas as pd
import numpy as np
import pytest

from quantgpt import fundamental_history as fh
from quantgpt.fundamental_history import FundamentalHistoryError
from quantgpt.xingyao_client import XingYaoError

logger = logging.getLogger(__name__)
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "xingyao_financials_probe.json"


@pytest.fixture(autouse=True)
def xy_cache_dir(tmp_path, monkeypatch):
    """所有 mock 测试重定向星耀数据根到 tmp_path，不碰真实数据根。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    return tmp_path


def fixture() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 真实 schema 夹具固化


def test_fixture_locked_and_required_fields_are_real_columns() -> None:
    """模块用到的每个字段名都必须出现在 2026-12-05 实测 schema 里（真实 schema 固化）。"""
    fx = fixture()
    assert fx["notes"]["window_semantics_measured"], "窗口语义必须记录"
    for table in ("income", "balance_sheet", "cash_flow", "dividend"):
        cols = set(fx["tables"][table]["columns"])
        assert fh.REQUIRED_COLUMNS[table] <= cols, f"{table} 必填列不在实测 schema"
        for logical, aliases in fh.FIELD_MAP[table].items():
            assert any(a in cols for a in aliases), f"{table}.{logical} 映射不到实测列"
    # 公告日/报告期字段必须显式固定（禁止用 REPORT_PERIOD 期末对齐做 PIT）
    assert "ANN_DATE" in fh.REQUIRED_COLUMNS["income"]
    assert "REPORTING_PERIOD" in fh.REQUIRED_COLUMNS["income"]
    assert "REPORT_PERIOD" in fh.REQUIRED_COLUMNS["dividend"]


# ------------------------------------------------------------------ 假客户端与合成报表（列名取真实 schema）


def resp(table: str, rows: list[dict], n: int | None = None, truncated: bool = False) -> dict[str, Any]:
    return {"rows": rows, "n": len(rows) if n is None else n, "truncated": truncated}


class FakeXY:
    """按表脚本应答的假星耀客户端；script 项为 dict（应答）或 Exception（抛出，按次消费）。"""

    def __init__(self, script: dict[str, list[Any]] | None = None, days: list[int] | None = None) -> None:
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.days = days or []

    def query(self, table: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((table, copy.deepcopy(params)))
        queue = self.script.get(table, [])
        if not queue:
            return resp(table, [])
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def calendar(self, start=None, end=None, market=None) -> dict[str, Any]:
        return {"days": list(self.days), "n": len(self.days), "market": market or "SH"}

    def code_list(self, security_type=None) -> dict[str, Any]:
        return {"rows": [{"code": c} for c in CODES_ALL]}

    def calls_for(self, table: str) -> list[dict[str, Any]]:
        return [p for (t, p) in self.calls if t == table]


# 600001 工业（全序列） 600002 金融(银行) 600003/600004 工业（最小） 600005 零分母
CODES_ALL = ["600001", "600002", "600003", "600004", "600005"]


def market(code: str) -> str:
    return f"{code}.{'SH' if code.startswith('6') else 'SZ'}"


def inc_row(code, period, ann, rev, cost, op_profit, np_excl, np_incl, rd=None, nr=None, eps=None,
           *, st=1, rt=1):
    return {
        "code": code, "MARKET_CODE": market(code), "SECURITY_NAME": "测试",
        "STATEMENT_TYPE": st, "REPORT_TYPE": rt,
        "REPORTING_PERIOD": period, "ANN_DATE": ann, "ACTUAL_ANN_DATE": ann,
        "IS_CALCULATION": 0,
        "OPERA_REV": rev, "TOT_OPERA_REV": rev, "LESS_OPERA_COST": cost, "TOT_OPERA_COST": cost,
        "OPERA_PROFIT": op_profit,
        "NET_PRO_EXCL_MIN_INT_INC": np_excl, "NET_PRO_INCL_MIN_INT_INC": np_incl,
        "NET_PRO_AFTER_DED_NR_GL": nr, "RD_EXP": rd, "BASIC_EPS": eps,
        "INCOME_TAX": None, "TOTAL_PROFIT": op_profit,
    }


def bs_row(code, period, ann, assets, liab, cur_assets, cur_liab, inv, recv, equity, shares,
           *, st=1, rt=1):
    return {
        "code": code, "MARKET_CODE": market(code),
        "STATEMENT_TYPE": st, "REPORT_TYPE": rt,
        "REPORTING_PERIOD": period, "ANN_DATE": ann, "ACTUAL_ANN_DATE": ann,
        "IS_CALCULATION": 0,
        "TOTAL_ASSETS": assets, "TOTAL_LIAB": liab,
        "TOTAL_CUR_ASSETS": cur_assets, "TOTAL_CUR_LIAB": cur_liab,
        "INV": inv, "ACC_RECEIVABLES": recv, "ACCOUNTS_RECEIVABLE": None,
        "TOT_SHARE_EQUITY_EXCL_MIN_INT": equity, "CAP_STOCK": shares,
    }


def cf_row(code, period, ann, ocf, *, st=1, rt=1):
    return {
        "code": code, "MARKET_CODE": market(code),
        "STATEMENT_TYPE": st, "REPORT_TYPE": rt,
        "REPORTING_PERIOD": period, "ANN_DATE": ann, "ACTUAL_ANN_DATE": ann,
        "IS_CALCULATION": 0,
        "NET_CASH_FLOWS_OPERA_ACT": ocf, "NET_CASH_FLOWS_INV_ACT": None,
        "NET_CASH_FLOWS_FIN_ACT": None,
    }


def div_row(code, period, ann, per_share, base_share, *, progress=1):
    return {
        "code": code, "MARKET_CODE": market(code), "DIV_PROGRESS": progress,
        "DVD_PER_SHARE_PRE_TAX_CASH": per_share, "REPORT_PERIOD": period,
        "ANN_DATE": ann, "DIV_BASESHARE": base_share,
        "DATE_EX": None, "DATE_EQY_RECORD": None,
    }


def script_income() -> dict[str, list[Any]]:
    rows_600001 = [
        inc_row("600001", "20221231", "20230315", 3000, 1800, 600, 600, 630, rd=300, nr=500, eps=0.6),
        inc_row("600001", "20230331", "20230425", 1000, 600, 200, 200, 210, rd=100),
        inc_row("600001", "20231231", "20240320", 4000, 2400, 800, 800, 840, rd=400, nr=600, eps=0.8),
        inc_row("600001", "20240331", "20240426", 1200, 700, 240, 240, 252, rd=100),
    ]
    rows_600002 = [  # 银行：无经营现金流结构缺失列
        inc_row("600002", "20221231", "20230310", 900, None, 100, 100, 100),
        inc_row("600002", "20231231", "20240315", 1000, None, 120, 120, 120),
    ]
    rows_min = [
        inc_row("600003", "20221231", "20230312", 1000, 600, 150, 150, 160),
        inc_row("600003", "20231231", "20240318", 1200, 700, 180, 180, 190),
        inc_row("600004", "20221231", "20230313", 800, 500, 100, 100, 110),
        inc_row("600004", "20231231", "20240319", 900, 560, 120, 120, 130),
        inc_row("600005", "20231231", "20240321", 500, 300, 50, 60, 60),  # 零股本/零流动负债见 bs
        inc_row("600003", "20240331", "20240426", 350, 200, 40, 45, 48),
        inc_row("600004", "20240331", "20240426", 250, 160, 30, 32, 34),
    ]
    # 同一报告期多次公告：20240331 先 20240426（真值）后 20240429 更正（错误值）——取最早
    rows_600001.append(inc_row("600001", "20240331", "20240429", 9999, 700, 240, 240, 252, rd=100))
    return {"income": [resp("income", rows_600001 + rows_600002 + rows_min)]}


def script_balance() -> dict[str, list[Any]]:
    rows = [
        bs_row("600001", "20221231", "20230315", 4000, 2000, 1600, 800, 400, 500, 2000, 1000),
        bs_row("600001", "20231231", "20240320", 5000, 2500, 2000, 1000, 500, 600, 2500, 1000),
        bs_row("600001", "20240331", "20240426", 5200, 2600, 2100, 1050, 520, 650, 2600, 1000),
        bs_row("600001", "20240331", "20240429", 5200, 2600, 2100, 1050, 520, 650, 2600, 1000),  # 更正公告(同值)
        bs_row("600002", "20221231", "20230310", 9000, 8100, None, None, None, None, 900, 1000),
        bs_row("600002", "20231231", "20240315", 10000, 9000, None, None, None, None, 1000, 1000),
        bs_row("600003", "20221231", "20230312", 1500, 700, 700, 400, 300, 200, 800, 400),
        bs_row("600003", "20231231", "20240318", 1800, 900, 900, 500, 350, 250, 900, 400),
        bs_row("600004", "20221231", "20230313", 1200, 600, 600, 300, 250, 150, 600, 300),
        bs_row("600004", "20231231", "20240319", 1300, 650, 650, 350, 260, 160, 650, 300),
        bs_row("600005", "20231231", "20240321", 700, 300, 300, 0, 100, 50, 400, 0),  # 零股本/零流动负债
    ]
    return {"balance_sheet": [resp("balance_sheet", rows)]}


def script_cash() -> dict[str, list[Any]]:
    rows = [
        cf_row("600001", "20221231", "20230315", 500),
        cf_row("600001", "20231231", "20240320", 600),
        cf_row("600001", "20240331", "20240426", 100),
        cf_row("600002", "20231231", "20240315", None),  # 银行现金流表缺该行（结构性缺失）
        cf_row("600003", "20221231", "20230312", 140),
        cf_row("600003", "20231231", "20240318", 180),
        cf_row("600004", "20231231", "20240319", 110),
        cf_row("600005", "20231231", "20240321", 40),
    ]
    return {"cash_flow": [resp("cash_flow", rows)]}


def script_dividend() -> dict[str, list[Any]]:
    rows = [
        div_row("600001", "20231231", "20240510", 0.4, 1000),
        div_row("600002", "20231231", "20240513", 0.1, 1000),
    ]
    return {"dividend": [resp("dividend", rows)]}


def all_script() -> dict[str, list[Any]]:
    s = {}
    s.update(script_income())
    s.update(script_balance())
    s.update(script_cash())
    s.update(script_dividend())
    return s


INDUSTRY_DF = pd.DataFrame({
    "stock_code": ["600001", "600002", "600003", "600004", "600005"],
    "sw1": ["食品饮料", "银行", "食品饮料", "医药生物", "电子"],
})

CAL_DAYS = [20240318, 20240319, 20240320, 20240321, 20240422, 20240423, 20240424, 20240425,
            20240426, 20240429, 20240430, 20240506, 20240507, 20240508, 20240509, 20240510,
            20240513, 20240514, 20240515]


def pull_all(client: FakeXY, *, resume: bool = True, batch: int = 200, sleep=None) -> dict[str, Any]:
    return fh.pull_statements(
        ["income", "balance_sheet", "cash_flow", "dividend"],
        start="20140101", end="20240531", batch=batch, resume=resume,
        codes=CODES_ALL, client=client, sleep=sleep or (lambda s: None),
    )


def build_panel(client: FakeXY | None = None, **kw) -> dict[str, Any]:
    kw.setdefault("trading_days", CAL_DAYS)
    kw.setdefault("industry_df", INDUSTRY_DF)
    return fh.build_pit_panel(start="20140101", end="20240531", **kw)


def derived(client: FakeXY) -> pd.DataFrame:
    pull_all(client)
    return fh.derive_indicators(fh.load_statements(), INDUSTRY_DF)


# ------------------------------------------------------------------ pull_statements：分批 / 请求体 / 校验


def test_pull_batches_codes_and_never_sends_begin_date(tmp_path) -> None:
    client = FakeXY(script=all_script())
    stats = pull_all(client, batch=2)
    assert stats["batches_total"] >= 3
    for table in ("income", "balance_sheet", "cash_flow", "dividend"):
        calls = client.calls_for(table)
        assert calls, table
        for params in calls:
            assert "begin_date" not in params, "绝不传 begin_date"
            assert len(params["code_list"]) <= 2
    for table in ("income", "balance_sheet", "cash_flow", "dividend"):
        path = fh.financial_table_path(table)
        assert path.exists() and len(pd.read_parquet(path)) > 0


def test_pull_validates_row_count_and_required_columns(tmp_path) -> None:
    # n 与行数不符 → 该表拒写（旧文件保留）
    client = FakeXY(script=all_script())
    pull_all(client)
    income_rows = pd.read_parquet(fh.financial_table_path("income"))
    bad = FakeXY(script={"income": [resp("income", [{"code": "600001"}], n=5)]})
    with pytest.raises(FundamentalHistoryError):
        fh.pull_statements(["income"], start="20140101", end="20240531", batch=200, resume=False,
                           codes=CODES_ALL, client=bad, sleep=lambda s: None)
    assert len(pd.read_parquet(fh.financial_table_path("income"))) == len(income_rows)
    # 缺必填列（无 ANN_DATE）→ 拒写
    bad2 = FakeXY(script={"income": [resp("income", [{"code": "600001", "REPORTING_PERIOD": "20240331", "OPERA_REV": 1}])]})
    with pytest.raises(FundamentalHistoryError):
        fh.pull_statements(["income"], start="20140101", end="20240531", resume=False,
                           codes=CODES_ALL, client=bad2, sleep=lambda s: None)
    assert len(pd.read_parquet(fh.financial_table_path("income"))) == len(income_rows)
    # truncated=true → 自适应拆批（不再整表中止；子批无数据时行数不变）
    bad3 = FakeXY(script={"income": [resp("income", income_rows.to_dict("records"), truncated=True)]})
    stats3 = fh.pull_statements(["income"], start="20140101", end="20240531", resume=False,
                                codes=CODES_ALL, client=bad3, sleep=lambda s: None)
    assert stats3["tables"]["income"]["batches_ok"] == 2  # 5 码拆成 2+3
    assert len(pd.read_parquet(fh.financial_table_path("income"))) == len(income_rows)


def test_pull_drops_rows_with_bad_ann_date_keeps_good_rows(tmp_path) -> None:
    rows = script_income()["income"][0]["rows"]
    bad = copy.deepcopy(rows)
    bad[0]["ANN_DATE"] = "2024/04/26"  # 非法格式（非 8 位日期）→ 该行丢弃
    bad[1]["ANN_DATE"] = "2024-04-26"  # ISO 可归一 → 保留
    client = FakeXY(script={"income": [resp("income", bad)]})
    stats = fh.pull_statements(["income"], start="20140101", end="20240531", resume=False,
                               codes=CODES_ALL, client=client, sleep=lambda s: None)
    df = pd.read_parquet(fh.financial_table_path("income"))
    assert stats["tables"]["income"]["dropped_bad_rows"] >= 1
    anns = {str(a) for a in df["ANN_DATE"]}
    assert "20240426" in anns and "2024/04/26" not in anns
    assert (df["ANN_DATE"].astype(str).str.fullmatch(r"\d{8}")).all()


def test_pull_retry_backoff_on_busy_errors(tmp_path) -> None:
    slept: list[float] = []
    inc_script = [
        XingYaoError("UPSTREAM_BUSY", "busy", 429),
        XingYaoError("NETWORK", "timeout"),
        all_script()["income"][0],
    ]
    client = FakeXY(script={**{k: v for k, v in all_script().items() if k != "income"}, "income": inc_script})
    stats = pull_all(client, sleep=slept.append)
    assert slept == [2.0, 4.0]  # 指数退避 2s → 4s
    assert stats["tables"]["income"]["batches_ok"] == 1


def test_pull_500_exhaustion_isolates_batch_failure(tmp_path) -> None:
    """持续 500：重试耗尽 → 该批次记入 state 并继续其它表（部分批次失败不拖死全表）。"""
    client = FakeXY(script={**{k: v for k, v in all_script().items() if k != "income"},
                            "income": [XingYaoError("INTERNAL", "boom", 500)] * 10})
    stats = pull_all(client, sleep=lambda s: None)
    assert stats["tables"]["income"]["batches_failed"] == 1
    assert stats["tables"]["balance_sheet"]["batches_ok"] == 1
    assert fh.financial_table_path("balance_sheet").exists()
    assert not fh.financial_table_path("income").exists()
    state = json.loads(fh.table_state_path("income").read_text(encoding="utf-8"))
    assert state["failed_batches"] and not state["done_batches"]


def test_pull_resume_skips_done_batches_and_retries_failed(tmp_path) -> None:
    client1 = FakeXY(script={**{k: v for k, v in all_script().items() if k != "income"},
                             "income": [XingYaoError("INTERNAL", "boom", 500)] * 10})
    stats1 = pull_all(client1)
    assert stats1["tables"]["income"]["batches_failed"] == 1

    client2 = FakeXY(script=all_script())
    stats2 = pull_all(client2)  # resume=True 默认
    # 已完成的表不再发请求；失败过的 income 批次重拉（不进 skipped）
    assert stats2["tables"]["balance_sheet"]["resumed_skipped"] >= 1
    assert not client2.calls_for("balance_sheet")
    assert stats2["tables"]["income"]["resumed_skipped"] == 0
    assert len(client2.calls_for("income")) == 1
    assert stats2["tables"]["income"]["batches_ok"] == 1
    assert fh.financial_table_path("income").exists()

    # resume=False → 全部重拉
    client3 = FakeXY(script=all_script())
    stats3 = pull_all(client3, resume=False)
    assert stats3["tables"]["balance_sheet"]["resumed_skipped"] == 0
    assert client3.calls_for("balance_sheet")


def test_pull_empty_response_and_dedup_merge(tmp_path) -> None:
    client = FakeXY(script=all_script())
    pull_all(client)
    income_before = len(pd.read_parquet(fh.financial_table_path("income")))
    # 空响应：不落盘、不报错、批次记 done
    empty = FakeXY(script={"income": [resp("income", [])]})
    stats = fh.pull_statements(["income"], start="20140101", end="20240531", resume=False,
                               codes=CODES_ALL, client=empty, sleep=lambda s: None)
    assert stats["tables"]["income"]["rows_new"] == 0
    assert len(pd.read_parquet(fh.financial_table_path("income"))) == income_before
    # 重复拉同一批：合并去重，不翻倍
    dup = FakeXY(script=all_script())
    fh.pull_statements(["income"], start="20140101", end="20240531", resume=False,
                       codes=CODES_ALL, client=dup, sleep=lambda s: None)
    df = pd.read_parquet(fh.financial_table_path("income"))
    assert len(df) == income_before
    assert not df.duplicated(subset=["code", "REPORTING_PERIOD", "ANN_DATE", "STATEMENT_TYPE", "REPORT_TYPE"]).any()


def test_pull_atomic_write_failure_keeps_old_cache(tmp_path, monkeypatch) -> None:
    client = FakeXY(script=all_script())
    pull_all(client)
    income_rows = len(pd.read_parquet(fh.financial_table_path("income")))

    def boom(self, path, *a, **kw):
        raise OSError("disk on fire")

    monkeypatch.setattr(pd.DataFrame, "to_parquet", boom)
    with pytest.raises(OSError):
        pull_all(FakeXY(script=all_script()), resume=False)
    # 不调 monkeypatch.undo()（会连带撤销 autouse 夹具的 env 重定向）；读路径不受影响
    assert len(pd.read_parquet(fh.financial_table_path("income"))) == income_rows
    assert not list(fh.financials_dir().glob("*.parquet.tmp"))
    assert not list(fh.financials_dir().rglob("*.parquet.tmp"))


# ------------------------------------------------------------------ derive_indicators：手工小样本算例


def indicator(df: pd.DataFrame, code: str, period: str, name: str):
    m = df[(df["code"] == code) & (df["report_period"] == period) & (df["indicator"] == name)]
    assert len(m) == 1, (code, period, name)
    return float(m.iloc[0]["value"])


def test_derive_indicator_formulas_hand_computed(client=None) -> pd.DataFrame:
    client = client or FakeXY(script=all_script())
    out = derived(client)
    assert len(out) > 0
    # 600001 / 20231231（年报=全年）
    assert indicator(out, "600001", "20231231", "gross_margin") == pytest.approx(0.4)
    assert indicator(out, "600001", "20231231", "net_margin") == pytest.approx(0.2)
    assert indicator(out, "600001", "20231231", "operating_margin") == pytest.approx(0.2)
    assert indicator(out, "600001", "20231231", "roe_ttm") == pytest.approx(800 / 2500)
    assert indicator(out, "600001", "20231231", "roa_ttm") == pytest.approx(840 / 5000)
    assert indicator(out, "600001", "20231231", "eps_ttm") == pytest.approx(0.8)
    assert indicator(out, "600001", "20231231", "bps") == pytest.approx(2.5)
    assert indicator(out, "600001", "20231231", "debt_ratio") == pytest.approx(0.5)
    assert indicator(out, "600001", "20231231", "current_ratio") == pytest.approx(2.0)
    assert indicator(out, "600001", "20231231", "quick_ratio") == pytest.approx(1.5)
    assert indicator(out, "600001", "20231231", "asset_turnover_ttm") == pytest.approx(4000 / 5000)
    assert indicator(out, "600001", "20231231", "receivables_turnover_ttm") == pytest.approx(4000 / 550)
    assert indicator(out, "600001", "20231231", "inventory_turnover_ttm") == pytest.approx(2400 / 450)
    assert indicator(out, "600001", "20231231", "ocf_to_netprofit") == pytest.approx(600 / 840)
    assert indicator(out, "600001", "20231231", "accruals") == pytest.approx((840 - 600) / 5000)
    assert indicator(out, "600001", "20231231", "rd_ratio") == pytest.approx(400 / 4000)
    assert indicator(out, "600001", "20231231", "non_recurring_ratio") == pytest.approx(0.25)
    # 600001 / 20240331（TTM = 本期 + 上年年报 - 上年同期；最早公告 20240426 的真值，不是 20240429 更正）
    ttm_rev = 1200 + 4000 - 1000
    assert indicator(out, "600001", "20240331", "roe_ttm") == pytest.approx((240 + 800 - 200) / 2600)
    assert indicator(out, "600001", "20240331", "roa_ttm") == pytest.approx((252 + 840 - 210) / 5200)
    assert indicator(out, "600001", "20240331", "eps_ttm") == pytest.approx((240 + 800 - 200) / 1000)
    assert indicator(out, "600001", "20240331", "asset_turnover_ttm") == pytest.approx(ttm_rev / 5200)
    assert indicator(out, "600001", "20240331", "receivables_turnover_ttm") == pytest.approx(ttm_rev / 625)
    ttm_cogs = 700 + 2400 - 600
    assert indicator(out, "600001", "20240331", "inventory_turnover_ttm") == pytest.approx(ttm_cogs / 510)
    assert indicator(out, "600001", "20240331", "revenue_yoy") == pytest.approx(1200 / 1000 - 1)
    assert indicator(out, "600001", "20240331", "net_profit_yoy") == pytest.approx(240 / 200 - 1)
    # 股息支付率 = 期内现金股息总额 / 归母净利（0.4*1000 / 800）
    assert indicator(out, "600001", "20231231", "dividend_payout") == pytest.approx(0.5)
    # 指标数量 ≥20
    assert out["indicator"].nunique() >= 20, sorted(out["indicator"].unique())
    # 比率口径 = 小数（不乘 100）
    assert 0.0 < indicator(out, "600001", "20231231", "debt_ratio") < 1.0
    return out


def test_derive_keeps_nan_never_zero_fill() -> None:
    out = derived(FakeXY(script=all_script()))
    # 零分母 → NaN（不是 0 / inf）
    assert pd.isna(indicator(out, "600005", "20231231", "bps"))
    assert pd.isna(indicator(out, "600005", "20231231", "current_ratio"))
    assert pd.isna(indicator(out, "600005", "20231231", "eps_ttm"))
    # TTM 缺上年同期 → NaN（20230331 只有 600001，无 20220331）
    assert pd.isna(indicator(out, "600001", "20230331", "roe_ttm"))
    # 无现金流数据 → NaN（600004 缺 20221231 现金流）
    assert pd.isna(indicator(out, "600004", "20221231", "ocf_to_netprofit"))
    z = out[(out["code"] == "600005") & (out["report_period"] == "20231231")]
    # 绝对额直通列（T28 阶段 B）例外：600005 的 CAP_STOCK 本来就是 0，期末股本照实给 0.0，
    # 那是原值不是「缺就填 0」。所有比率（任何除法的结果）仍然一个 0 都不许有。
    passthrough = {"revenue_ttm", "net_profit_ttm", "equity", "assets", "total_share", "nav", "dps_ttm"}
    ratios = z[~z["indicator"].isin(passthrough)]
    assert (ratios["value"].fillna(-999) != 0).all() or ratios["value"].isna().all()
    assert float(z.loc[z["indicator"] == "total_share", "value"].iloc[0]) == 0.0
    # 零股本只让「股本作分母」的比率变 NaN（bps/eps_ttm 上面已断言）；分母是权益的照旧给数
    assert indicator(out, "600005", "20231231", "equity_multiplier") == pytest.approx(700.0 / 400.0)


def test_derive_marks_financial_industry() -> None:
    out = derived(FakeXY(script=all_script()))
    fin = out[out["code"] == "600002"]
    assert fin["financial"].all()
    assert not out[out["code"] == "600001"]["financial"].any()
    # 银行结构性缺失：流动比率/存货周转保留 NaN（不填 0），但安全性比率可用
    assert pd.isna(indicator(out, "600002", "20231231", "current_ratio"))
    assert pd.isna(indicator(out, "600002", "20231231", "inventory_turnover_ttm"))
    assert indicator(out, "600002", "20231231", "debt_ratio") == pytest.approx(0.9)


def test_derive_filters_invalid_statement_variants() -> None:
    """合并报表变体过滤：ST/RT 变体行与单季变体不参与派生（也不产生重复指标行）。"""
    script = {k: [copy.deepcopy(v[0])] for k, v in all_script().items()}
    script["income"][0]["rows"].append(
        inc_row("600001", "20240331", "20240426", 5555555, 700, 240, 240, 252, st=2, rt=1))  # 单季变体
    script["income"][0]["n"] += 1
    client = FakeXY(script=script)
    out = derived(client)
    assert indicator(out, "600001", "20240331", "gross_margin") == pytest.approx((1200 - 700) / 1200)


def test_derive_earliest_announcement_wins_per_report_period() -> None:
    out = derived(FakeXY(script=all_script()))
    # 600001 20240331 两条公告 20240426 / 20240429（后者 revenue=9999 是更正）→ 取最早
    rows = out[(out["code"] == "600001") & (out["report_period"] == "20240331")]
    assert (rows["ann_date"] == "20240426").all()
    assert indicator(out, "600001", "20240331", "gross_margin") == pytest.approx((1200 - 700) / 1200)


# ------------------------------------------------------------------ build_pit_panel：ANN+1 生效 / 覆盖率 / meta


def test_build_panel_effective_on_next_trading_day(tmp_path) -> None:
    pull_all(FakeXY(script=all_script()))
    out = build_panel()
    panel, meta = out["panel"], out["meta"]
    assert isinstance(panel, pd.DataFrame) and len(panel) > 0
    assert set(fh.PANEL_COLUMNS) <= set(panel.columns)
    # 600001 20231231 公告 20240320 → 生效 20240321（公告当日无值、前一交易日无值）
    sub = panel[(panel["code"] == "600001") & (panel["report_period"] == "20231231")
                & (panel["indicator"] == "debt_ratio")]
    assert len(sub) == 1
    assert sub.iloc[0]["trade_date"] == 20240321 and int(sub.iloc[0]["ann_date"]) == 20240320
    # 公告日/公告前一日都没有该报告期值（前视断言）
    earlier = panel[(panel["code"] == "600001") & (panel["indicator"] == "debt_ratio")
                    & (panel["trade_date"] <= 20240320) & (panel["report_period"] == "20231231")]
    assert earlier.empty
    # 600001 20240331 最早公告 20240426（周六，非交易日）→ 下一交易日 20240429
    q1 = panel[(panel["code"] == "600001") & (panel["report_period"] == "20240331")
               & (panel["indicator"] == "roe_ttm")]
    assert q1.iloc[0]["trade_date"] == 20240429
    # 全面板：任何报告期值都严格晚于其公告日
    assert (panel["trade_date"].astype(int) > panel["ann_date"].astype(int)).all()
    # meta 落盘
    meta_file = json.loads(fh.panel_meta_path().read_text(encoding="utf-8"))
    assert meta_file["indicators"]["debt_ratio"]["periods"]["20231231"]["coverage"] >= 0.6
    assert meta_file["indicators"]["debt_ratio"]["periods"]["20231231"]["usable"] is True
    assert fh.panel_path().exists()


def test_build_panel_coverage_threshold_and_financial_column(tmp_path) -> None:
    pull_all(FakeXY(script=all_script()))
    out = build_panel()
    periods = out["meta"]["indicators"]
    # rd_ratio 只有 600001 有研发费用（非金融样本 4 只中 1 只 → 25% < 60%）→ 不可用
    rd_2023 = periods["rd_ratio"]["periods"]["20231231"]
    assert rd_2023["coverage"] == pytest.approx(0.25) and rd_2023["usable"] is False
    # debt_ratio 全部可得 → 可用；金融行业单列、不入分母
    dr = periods["debt_ratio"]["periods"]["20231231"]
    assert dr["codes"] == 4 and dr["financial_codes"] == 1
    assert dr["coverage"] >= 0.6 and dr["usable"] is True
    assert dr["financial_coverage"] == pytest.approx(1.0)


def test_load_factor_filters_unusable_quadrant_and_universe(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_PIT_COVERAGE_POLICY", fh.COVERAGE_POLICY_STRICT)  # 旧口径：meta usable 整期剔除
    pull_all(FakeXY(script=all_script()))
    build_panel()
    # 不可用季度（rd_ratio 20231231 覆盖率 25%）→ 自动剔除
    lf_rd = fh.load_factor("rd_ratio", "20240321", "20240428")
    assert lf_rd.empty
    # 可用指标：全量
    lf = fh.load_factor("debt_ratio", "20240101", "20240531")
    assert set(lf["code"]) >= {"600001", "600003", "600004"}
    assert (lf["trade_date"].astype(int) >= 20240101).all() and (lf["trade_date"].astype(int) <= 20240531).all()
    assert lf["indicator"].eq("debt_ratio").all()
    # universe 过滤 + 日期窗
    lf2 = fh.load_factor("debt_ratio", "20240401", "20240531", universe=["600001"])
    assert set(lf2["code"]) == {"600001"}
    assert (lf2["trade_date"].astype(int) >= 20240422).all()
    # 不存在的指标 → 空 DataFrame（不抛）
    assert fh.load_factor("no_such_indicator", "20240101", "20240531").empty


# ------------------------------------------------------------------ 真实探针（默认 skip；只 1 码单季窗口）


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_real_income_balance_sheet_600519_single_quarter(monkeypatch) -> None:
    """真实星耀：600519 单码、公告窗口 20240401-20240430；落真实数据根。

    验收: 拉取成功；derive 出 ≥5 个非空指标；PIT 面板首日值日期 = 公告日 + 1 交易日。
    """
    monkeypatch.delenv("QUANTGPT_XINGYAO_DIR", raising=False)
    client = fh.default_client(timeout=120)
    try:
        stats = fh.pull_statements(["income", "balance_sheet"], start="20240401", end="20240430",
                                   codes=["600519"], client=client, resume=False)
    except FundamentalHistoryError as exc:
        pytest.skip(f"上游不可用/繁忙: {exc}")
    assert stats["tables"]["income"]["batches_ok"] == 1
    assert stats["tables"]["income"]["rows_new"] > 0

    stmts = fh.load_statements(tables=["income", "balance_sheet"])
    derived_df = fh.derive_indicators(stmts)  # 无行业数据 → 不标金融，只验证可导出
    usable = derived_df.dropna(subset=["value"])
    assert usable["indicator"].nunique() >= 5, f"仅 {sorted(usable['indicator'].unique())}"

    cal = client.calendar("20240401", "20240605")
    days = sorted(int(d) for d in cal["days"])
    panel_df = fh.build_pit_panel(start="20240401", end="20240430", tables=["income", "balance_sheet"],
                                  trading_days=days)
    panel = panel_df["panel"]
    sub = panel[(panel["code"] == "600519") & (panel["value"].notna())].sort_values("trade_date")
    assert len(sub) > 0
    first = sub.iloc[0]
    ann = int(first["ann_date"])
    expected = min(d for d in days if d > ann)
    assert int(first["trade_date"]) == expected, (first["trade_date"], ann, expected)
    assert (panel["trade_date"].astype(int) > panel["ann_date"].astype(int)).all()
    logger.info("[PROBE-T4B] 600519 公告=%s 生效=%s 指标=%s rows=%s",
                ann, expected, sorted(usable["indicator"].unique())[:8], len(sub))


def test_pull_statements_splits_truncated_batches(xy_cache_dir):
    """服务端截断时自适应对半拆批：4 码 → 2+2，全部落盘，不再整表中止。"""
    codes = ["600001", "600002", "600003", "600004"]
    full = [inc_row(c, "20240331", "20240426", 100, 60, 20, 20, 20) for c in codes]
    script = {
        "income": [
            resp("income", [], truncated=True),          # 4 码批次被截断
            resp("income", full[:2]),                    # 前半 2 码正常
            resp("income", full[2:]),                    # 后半 2 码正常
        ]
    }
    client = FakeXY(script)
    stats = fh.pull_statements(["income"], start="20240401", end="20240430",
                               codes=codes, batch=4, resume=False, client=client)
    t = stats["tables"]["income"]
    assert t["batches_ok"] == 2, t
    assert t["batches_failed"] == 0
    assert t["rows_total"] >= 4
    assert len(client.calls_for("income")) == 3  # 1 次截断 + 2 次拆分


def test_pull_statements_truncated_single_code_recorded_failed(xy_cache_dir):
    """单码仍截断 → 记 failed 继续，不抛错、不落盘半截。"""
    client = FakeXY({"income": [resp("income", [], truncated=True)]})
    stats = fh.pull_statements(["income"], start="20240401", end="20240430",
                               codes=["600001"], batch=1, resume=False, client=client)
    t = stats["tables"]["income"]
    assert t["batches_failed"] == 1 and t["batches_ok"] == 0


def test_pull_statements_defaults_to_server_side_read(xy_cache_dir):
    """SDK 本地读会忽略 code_list（实测 1 码→376 码/20 万行截断）→ 默认必须 is_local=False。"""
    client = FakeXY({"income": [resp("income", [inc_row("600001", "20240331", "20240426", 100, 60, 20, 20, 20)])]})
    fh.pull_statements(["income"], start="20240401", end="20240430",
                       codes=["600001"], batch=10, resume=False, client=client)
    params = client.calls_for("income")[0]
    assert params.get("is_local") is False

    client2 = FakeXY({"income": [resp("income", [inc_row("600001", "20240331", "20240426", 100, 60, 20, 20, 20)])]})
    fh.pull_statements(["income"], start="20240401", end="20240430",
                       codes=["600001"], batch=10, resume=False, client=client2,
                       is_local=True)
    assert client2.calls_for("income")[0].get("is_local") is True


def test_valid_variant_keeps_all_report_types(xy_cache_dir):
    """REPORT_TYPE 是报告类型(1/2/3/4)而非变体：中报/三季报/年报必须保留。

    历史 bug：只留 rt=1 → 每年只剩 0331，季度面板被退化成"年频"。
    """
    rows = [
        inc_row("600001", "20240331", "20240425", 100, 60, 20, 20, 20, rt=1),
        inc_row("600001", "20240630", "20240820", 210, 120, 45, 45, 45, rt=2),
        inc_row("600001", "20240930", "20241025", 330, 190, 70, 70, 70, rt=3),
        inc_row("600001", "20241231", "20250420", 460, 260, 100, 100, 100, rt=4),
    ]
    resp_rows = resp("income", rows)
    client = FakeXY({"income": [resp_rows]})
    fh.pull_statements(["income"], start="20240101", end="20251231",
                       codes=["600001"], batch=10, resume=False, client=client)
    df = fh.load_statements(tables=["income"])["income"]
    got = sorted(df[df["code"] == "600001"]["REPORTING_PERIOD"].astype(str))
    assert got == ["20240331", "20240630", "20240930", "20241231"]


def test_coalesce_numeric_takes_first_non_null_per_row() -> None:
    """应收映射必须逐行 coalesce：ACC_RECEIVABLES 稀疏、ACC_RECEIVABLE 完整。"""
    df = pd.DataFrame({
        "ACC_RECEIVABLES": [np.nan, 1.0],
        "ACC_RECEIVABLE": [2.0, 3.0],
    })
    out = fh._coalesce_numeric(df, ("ACC_RECEIVABLES", "ACC_RECEIVABLE"))
    assert out.tolist() == [2.0, 1.0]


def test_derive_receivables_turnover_uses_fallback_column(xy_cache_dir) -> None:
    pull_all(FakeXY(script=all_script()))
    stmts = fh.load_statements()
    bs = stmts["balance_sheet"].copy()
    # 模拟真实数据：ACC_RECEIVABLES 为空、ACC_RECEIVABLE 有值
    bs["ACC_RECEIVABLES"] = np.nan
    bs["ACC_RECEIVABLE"] = 100.0
    stmts["balance_sheet"] = bs
    derived = fh.derive_indicators(stmts, INDUSTRY_DF)
    rcv = derived[derived["indicator"] == "receivables_turnover_ttm"]
    assert len(rcv) > 0
    assert rcv["value"].notna().any(), "应收周转率应能从 ACC_RECEIVABLE 取值"


def test_dividend_payout_falls_back_to_cap_stock(xy_cache_dir) -> None:
    pull_all(FakeXY(script=all_script()))
    stmts = fh.load_statements()
    div = stmts["dividend"].copy()
    div["DIV_BASESHARE"] = np.nan  # 模拟基数缺失
    stmts["dividend"] = div
    derived = fh.derive_indicators(stmts, INDUSTRY_DF)
    pay = derived[derived["indicator"] == "dividend_payout"]
    assert len(pay) > 0
    assert pay["value"].notna().any(), "基数缺失时应回退到资产负债表 CAP_STOCK"
