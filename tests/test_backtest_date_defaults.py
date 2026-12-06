"""T10 日期口径单测：默认 2014-01-01 → 本地最新数据日，取消 10 年上限，start<2014 拒绝。

纪律：
- 全部走临时镜像目录（`QUANTGPT_MIRROR_DIR` 重定向），**不联网、不读真实数据根**；
  结束日一律从镜像 meta.json 推导，测试里不出现任何写死的「今天」。
- 真实探针在文件末尾，标 @pytest.mark.integration，默认 skip（XY_INTEGRATION=1 才跑）。
"""
from __future__ import annotations

import inspect
import json
import os
from typing import Any

import pytest

from quantgpt import schemas, task_store
from quantgpt.routes import backtest_tasks as bt

_MIN_DATE = "2014-01-01"
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"


# ------------------------------------------------------------------ 夹具：临时镜像元数据


def write_mirror_meta(mirror_dir, last_dates: list[int]) -> Any:
    """写一份最小可用的镜像 meta.json（列格式与真实 build_mirror.py 输出同构）。"""
    mirror_dir.mkdir(parents=True, exist_ok=True)
    codes = {
        f"sh_60000{i}": {"rows": 1200, "first": 20140102, "last": last}
        for i, last in enumerate(last_dates)
    }
    meta = {"built_at": "2026-12-05T00:00:00", "files": len(codes), "total_rows": 1200 * len(codes), "codes": codes}
    (mirror_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return mirror_dir


@pytest.fixture()
def mirror(tmp_path, monkeypatch):
    """默认日期测试的统一夹具：最新数据日 = 2026-12-04。"""
    mirror_dir = write_mirror_meta(tmp_path / "mirror", [20261204, 20261203, 20261204])
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(mirror_dir))
    return mirror_dir


@pytest.fixture(autouse=True)
def _clean_tasks():
    from quantgpt.task_store import tasks

    tasks.clear()
    yield
    tasks.clear()


# ------------------------------------------------------------------ 日期口径本体


def test_factor_research_min_date_is_2014_01_01() -> None:
    assert schemas.FACTOR_RESEARCH_MIN_DATE == _MIN_DATE


def test_latest_data_date_reads_mirror_meta(tmp_path, monkeypatch) -> None:
    write_mirror_meta(tmp_path / "mirror", [20261203, 20261204, 20260901])
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(tmp_path / "mirror"))
    assert schemas.latest_data_date() == "2026-12-04"


def test_latest_data_date_follows_the_mirror_not_a_hardcoded_date(tmp_path, monkeypatch) -> None:
    """换一份元数据 ⇒ 默认结束日跟着变（证明没有写死）。"""
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(tmp_path / "a"))
    write_mirror_meta(tmp_path / "a", [20250610])
    first = schemas.default_end_date()
    assert first == "2025-06-10"

    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(tmp_path / "b"))
    write_mirror_meta(tmp_path / "b", [20260119, 20260116])
    second = schemas.default_end_date()
    assert second == "2026-01-19"
    assert first != second


def test_latest_data_date_returns_none_without_mirror(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(tmp_path / "nothing-here"))
    assert schemas.latest_data_date() is None
    # 元数据缺失时不得回退到一个写死的日期（默认回退「今天」由 default_end_date 明确表达）
    assert schemas.default_end_date() == schemas.today_iso()


def test_date_range_error_accepts_the_full_2014_to_latest_window(mirror) -> None:
    assert schemas.date_range_error(_MIN_DATE, "2026-12-04") is None


def test_ten_year_cap_is_gone_everywhere() -> None:
    """10 年上限（task_store.MAX_DATE_RANGE_YEARS 与路由里的校验）必须彻底删除。"""
    assert not hasattr(task_store, "MAX_DATE_RANGE_YEARS")
    source = inspect.getsource(bt)
    assert "MAX_DATE_RANGE_YEARS" not in source
    # 30 年区间也不再被拒绝（只提示，不阻止）
    assert schemas.date_range_error("2014-01-01", "2044-01-01") is None


def test_start_before_factor_research_min_is_rejected_with_explicit_wording() -> None:
    message = schemas.date_range_error("2013-12-31", "2026-12-04")
    assert message is not None
    assert "因子研究最早 2014-01-01" in message
    assert "2013-12-31" in message

    # 恰好 2014-01-01 是允许的边界
    assert schemas.date_range_error(_MIN_DATE, "2014-12-31") is None


def test_inverted_range_is_still_rejected() -> None:
    message = schemas.date_range_error("2026-12-04", "2014-01-01")
    assert message is not None
    assert "开始日期必须早于结束日期" in message


def test_long_range_hint_is_advisory_only() -> None:
    """长区间给提示文案，但 date_range_error 仍为 None（不阻止提交）。"""
    hint = schemas.date_range_hint(_MIN_DATE, "2026-12-04")
    assert hint is not None
    assert "耗时" in hint
    assert schemas.date_range_error(_MIN_DATE, "2026-12-04") is None
    # 短区间不给提示
    assert schemas.date_range_hint("2024-01-01", "2025-01-01") is None


# ------------------------------------------------------------------ 请求模型默认值


def test_auto_backtest_defaults_are_min_date_to_latest_data_date(mirror) -> None:
    req = bt.AutoBacktestRequest(prompt="rank(close/ts_mean(close,20))")
    assert req.start_date == _MIN_DATE
    assert req.end_date == "2026-12-04"  # 来自夹具镜像，不是写死常量
    assert req.universe == "hs300"
    # T23(P3) 迁移（原断言 req.benchmark == "sh000001"）：请求层不再有默认基准，
    # 不传就是「随股票池解析」；真正生效的基准由 resolve_benchmark 决定（见下两条）。
    assert req.benchmark is None


def test_auto_backtest_default_end_follows_the_mirror(mirror, tmp_path, monkeypatch) -> None:
    write_mirror_meta(tmp_path / "other", [20240808])
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(tmp_path / "other"))
    req = bt.AutoBacktestRequest(prompt="rank(close)")
    assert req.end_date == "2024-08-08"


def test_start_before_2014_is_rejected_by_the_model() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as exc:
        bt.AutoBacktestRequest(prompt="rank(close)", start_date="2013-01-01", end_date="2026-12-04")
    assert "因子研究最早 2014-01-01" in str(exc.value)


# ------------------------------------------------------------------ 路由层（全 mock，不跑真实回测）


@pytest.fixture()
def stub_runner(monkeypatch):
    """把后台线程桩掉：只记录请求，不取数、不跑回测。"""
    seen: list[Any] = []

    def fake_run(task_id: str, req: Any, user_id: str) -> None:
        seen.append((task_id, req))

    monkeypatch.setattr(bt, "_run_backtest_task", fake_run)
    return seen


@pytest.mark.asyncio
async def test_route_accepts_2014_to_latest_full_range(client, auth_headers, mirror, stub_runner) -> None:
    """显式传 benchmark=sh000001 仍然生效（T23 迁移里必须保留的「显式优先」用例）。"""
    resp = await client.post("/api/v1/auto_backtest", json={
        "prompt": "rank(close/ts_mean(close,20))",
        "universe": "hs300",
        "benchmark": "sh000001",
        "start_date": _MIN_DATE,
        "end_date": "2026-12-04",
    }, headers=auth_headers)
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "pending"
    assert len(stub_runner) == 1

    from quantgpt.task_store import tasks

    params = tasks[body["task_id"]]["params"]
    assert params["start_date"] == _MIN_DATE and params["end_date"] == "2026-12-04"
    # 显式选择的基准优先于池配对
    assert params["benchmark"] == "sh000001"
    assert params["benchmark_source"] == "explicit"


@pytest.mark.asyncio
async def test_route_rejects_start_before_2014(client, auth_headers, mirror, stub_runner) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={
        "prompt": "rank(close)",
        "start_date": "2013-12-31",
        "end_date": "2026-12-04",
    }, headers=auth_headers)
    assert resp.status_code == 422
    assert "因子研究最早 2014-01-01" in resp.text
    assert stub_runner == []


@pytest.mark.asyncio
async def test_route_applies_new_defaults_when_dates_omitted(client, auth_headers, mirror, stub_runner) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={"prompt": "rank(close)"}, headers=auth_headers)
    assert resp.status_code == 202, resp.text
    from quantgpt.task_store import tasks

    params = tasks[resp.json()["task_id"]]["params"]
    assert params["start_date"] == _MIN_DATE
    assert params["end_date"] == "2026-12-04"
    # T23(P3) 迁移（原「默认基准 = sh000001」）：默认基准随股票池 —— hs300 池就是 hs300 基准
    assert params["benchmark"] == "hs300"
    assert params["benchmark_source"] == "paired"


@pytest.mark.asyncio
async def test_route_benchmark_defaults_follow_the_pool_for_every_pool(client, auth_headers, mirror, stub_runner) -> None:
    """T23(P3)：四个池都不传基准 ⇒ 各自配对的基准（sh000001 一次都不出现）。"""
    from quantgpt.task_store import tasks

    expected = {"hs300": "hs300", "zz500": "zz500", "csi1000": "csi1000", "sz50": "sz50"}
    for universe, want in expected.items():
        resp = await client.post("/api/v1/auto_backtest", json={
            "prompt": "rank(close)",
            "universe": universe,
            "start_date": _MIN_DATE,
            "end_date": "2026-12-04",
        }, headers=auth_headers)
        assert resp.status_code == 202, (universe, resp.text)
        params = tasks[resp.json()["task_id"]]["params"]
        assert params["benchmark"] == want, (universe, params["benchmark"])
        assert params["benchmark_source"] == "paired"
    assert all(t["params"]["benchmark"] != "sh000001" for t in tasks.values())


@pytest.mark.asyncio
async def test_route_rejects_unknown_universe_and_benchmark_names(client, auth_headers, mirror, stub_runner) -> None:
    for payload in (
        {"prompt": "rank(close)", "universe": "not-a-pool"},
        {"prompt": "rank(close)", "benchmark": "not-an-index"},
    ):
        resp = await client.post("/api/v1/auto_backtest", json=payload, headers=auth_headers)
        assert resp.status_code == 422, payload


@pytest.mark.asyncio
async def test_route_accepts_the_four_pools_and_four_benchmarks(client, auth_headers, mirror, stub_runner) -> None:
    """T10 的股票池/基准 + T23 的 auto/null：显式基准与「随股票池」都必须能通过校验。"""
    cases = [(u, "sh000001") for u in ("sz50", "hs300", "zz500", "csi1000")]
    cases += [("hs300", b) for b in ("sh000001", "sz50", "hs300", "zz500", "csi1000")]
    cases += [("hs300", b) for b in ("auto", None)]
    for universe, benchmark in cases:
            resp = await client.post("/api/v1/auto_backtest", json={
                "prompt": "rank(close)",
                "universe": universe,
                "benchmark": benchmark,
                "start_date": _MIN_DATE,
                "end_date": "2026-12-04",
            }, headers=auth_headers)
            assert resp.status_code == 202, (universe, benchmark, resp.text)


# ------------------------------------------------------------------ 真实探针（默认 skip）


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机镜像元数据；XY_INTEGRATION=1 才跑（只读）")
def test_integration_latest_data_date_matches_real_mirror() -> None:
    latest = schemas.latest_data_date()
    assert latest is not None and latest >= "2026-12-01"
    assert schemas.date_range_error(_MIN_DATE, latest) is None
    print(f"[PROBE] 默认回测区间 = {_MIN_DATE} → {latest}")
