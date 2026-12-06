"""T23(P3) 基准配对：resolve_benchmark 是唯一解析点（计划 v2 §4 / 决策 1）。

锁三件事：
1. 优先级：显式 requested > 池配对 > fallback_when_unpaired；``auto``/None 都算「没指定」；
2. **sh000001 永不因缺省生效**（它只在 reference_only 里），未配对的池回退并记 WARNING；
3. 三个入口（routes/backtest_tasks.py、routes/iteration_routes.py、mcp_server.py）都走同一个解析器，
   解析结果写进任务 params（落库的就是真正生效的基准 + 它的来源）。
"""

from __future__ import annotations

import inspect
import logging

import pytest

from quantgpt import benchmark_policy as bp
from quantgpt import schemas
from quantgpt.benchmark_policy import (
    AUTO,
    SOURCE_EXPLICIT,
    SOURCE_FALLBACK,
    SOURCE_PAIRED,
    allowed_benchmarks,
    describe_benchmark_source,
    resolve_benchmark,
)
from quantgpt.eval_profile import DEFAULT_PROFILE, EvalProfile

VALID_PAIRS = {
    "hs300": "hs300",
    "zz500": "zz500",
    "csi500": "zz500",   # 别名必须落到同一个基准
    "csi1000": "csi1000",
    "sz50": "sz50",
}


@pytest.fixture(autouse=True)
def _clean_tasks():
    from quantgpt.task_store import tasks

    tasks.clear()
    yield
    tasks.clear()


# ------------------------------------------------------------------ 解析规则本体


@pytest.mark.parametrize(("universe", "want"), sorted(VALID_PAIRS.items()))
def test_paired_pools_resolve_to_their_own_benchmark(universe, want) -> None:
    assert resolve_benchmark(universe, None) == (want, SOURCE_PAIRED)
    assert resolve_benchmark(universe, AUTO) == (want, SOURCE_PAIRED)
    assert resolve_benchmark(universe, "") == (want, SOURCE_PAIRED)
    assert resolve_benchmark(universe, "  ") == (want, SOURCE_PAIRED)


def test_auto_is_the_same_as_omitting_the_benchmark() -> None:
    assert resolve_benchmark("hs300", AUTO) == resolve_benchmark("hs300", None)


@pytest.mark.parametrize("universe", ["small_scale", "csi2000", "not-a-pool", "", None])
def test_unpaired_pools_fall_back_and_warn(universe, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="quantgpt.benchmark_policy"):
        name, source = resolve_benchmark(universe, None)
    assert (name, source) == (DEFAULT_PROFILE.benchmark_policy.fallback_when_unpaired, SOURCE_FALLBACK)
    assert name == "hs300"
    assert any("没有配对的基准" in rec.message for rec in caplog.records), caplog.text


def test_sh000001_never_wins_by_default_for_any_valid_universe() -> None:
    """决策 1 的核心：缺省路径一次都不能产出上证指数。"""
    for universe in sorted(schemas.VALID_UNIVERSES):
        name, source = resolve_benchmark(universe, None)
        assert name != "sh000001", universe
        assert name in allowed_benchmarks() - {"sh000001"} or source == SOURCE_FALLBACK
    # 它只在 reference_only 里，不在任何配对值/回退值里
    assert "sh000001" not in set(DEFAULT_PROFILE.benchmark_policy.pairing.values())
    assert DEFAULT_PROFILE.benchmark_policy.fallback_when_unpaired != "sh000001"


@pytest.mark.parametrize("requested", ["sh000001", "hs300", "zz500", "csi1000", "sz50"])
def test_explicit_choice_beats_the_pool_pairing(requested) -> None:
    name, source = resolve_benchmark("hs300", requested)
    assert (name, source) == (requested, SOURCE_EXPLICIT)
    # 即使池配对给出别的基准，显式值仍然优先
    assert resolve_benchmark("zz500", "sh000001") == ("sh000001", SOURCE_EXPLICIT)
    assert resolve_benchmark("csi1000", "sz50") == ("sz50", SOURCE_EXPLICIT)


def test_explicit_choice_beats_the_fallback_too() -> None:
    assert resolve_benchmark("csi2000", "sh000001") == ("sh000001", SOURCE_EXPLICIT)


@pytest.mark.parametrize("requested", ["not-an-index", "csi500", "SH000001"])
def test_explicit_names_outside_the_profile_are_rejected(requested) -> None:
    """显式值不静默替换：不在允许集合里就抛错（请求层通常已经 422，这里是第二道）。

    csi500 是**股票池别名**（解析成 zz500），不是可请求的基准名 —— 基准要用 zz500。
    """
    with pytest.raises(ValueError, match="不在本口径允许的基准"):
        resolve_benchmark("hs300", requested)


def test_explicit_name_tolerates_surrounding_whitespace() -> None:
    assert resolve_benchmark("hs300", "  sh000001 ") == ("sh000001", SOURCE_EXPLICIT)


def test_allowed_benchmarks_is_pairing_plus_reference() -> None:
    assert allowed_benchmarks() == {"hs300", "zz500", "csi1000", "sz50", "full_market", "sh000001"}


def test_non_string_requested_is_a_clear_error() -> None:
    with pytest.raises(ValueError, match="必须是字符串或 null"):
        resolve_benchmark("hs300", 123)


def test_resolution_follows_the_profile_not_a_hardcoded_table() -> None:
    """改口径 ⇒ 解析结果跟着变（证明配对来自 EvalProfile.benchmark_policy）。

    自定义档案可以把回退基准设成 sh000001 ——「sh000001 永不因缺省生效」约束的是**默认口径**，
    用户显式改口径当然可以换。
    """
    custom = EvalProfile.from_payload({**DEFAULT_PROFILE.payload(),
                                      "benchmark_policy": {
                                          "pairing": {"hs300": "zz500"},
                                          "reference_only": ["sh000001"],
                                          "fallback_when_unpaired": "sh000001",
                                      }})
    assert resolve_benchmark("hs300", None, custom) == ("zz500", SOURCE_PAIRED)
    assert resolve_benchmark("csi2000", None, custom) == ("sh000001", SOURCE_FALLBACK)
    # 自定义口径里没有的基准名不再被接受（默认口径的 hs300 在这份档案里不合法）
    with pytest.raises(ValueError, match="不在本口径允许的基准"):
        resolve_benchmark("hs300", "hs300", custom)


def test_source_labels_are_the_three_documented_values() -> None:
    assert describe_benchmark_source(SOURCE_EXPLICIT) == "显式选择"
    assert describe_benchmark_source(SOURCE_PAIRED) == "随股票池配对"
    assert describe_benchmark_source(SOURCE_FALLBACK) == "未配对回退"
    assert describe_benchmark_source("unknown") == "unknown"


def test_request_schema_accepts_auto_and_null_only_for_benchmark() -> None:
    assert schemas.validate_benchmark_value(None, None) is None
    assert schemas.validate_benchmark_value(None, "auto") == AUTO
    assert schemas.validate_benchmark_value(None, "  ") == AUTO
    assert schemas.validate_benchmark_value(None, "sh000001") == "sh000001"
    with pytest.raises(ValueError, match="auto"):
        schemas.validate_benchmark_value(None, "not-an-index")


# ------------------------------------------------------------------ T26(P6) full_market 配对（待 universe 支持）


def test_full_market_pool_pairs_to_the_full_market_benchmark() -> None:
    """计划 §9 T26：pairing 里有 full_market → full_market（中证全指 000985.SH）。"""
    for requested in (None, AUTO, "", "  "):
        assert resolve_benchmark("full_market", requested) == ("full_market", SOURCE_PAIRED)
    # 它不在 reference_only 里（不是「只有显式才生效」的对照基准），也不是回退基准
    assert "full_market" not in DEFAULT_PROFILE.benchmark_policy.reference_only
    assert DEFAULT_PROFILE.benchmark_policy.fallback_when_unpaired != "full_market"


def test_full_market_can_still_be_chosen_explicitly() -> None:
    assert resolve_benchmark("hs300", "full_market") == ("full_market", SOURCE_EXPLICIT)
    assert resolve_benchmark("csi2000", " full_market ") == ("full_market", SOURCE_EXPLICIT)


def test_full_market_pairing_is_declared_but_the_pool_does_not_exist_yet() -> None:
    """**待 universe 支持**（计划 §9 T26 与本任务书：不新增超大 universe）。

    这条测试锁的是「不可达」这个事实，不是配对本身：full_market 不在任何股票池清单里
    （schemas / market_data.UNIVERSES / universe_service），所以界面上选不到它。
    将来真要加全市场池，必须同时改：schemas.VALID_UNIVERSES、universe_service.INDEX_CODES、
    请求层 VALID_BENCHMARKS，以及这条断言。
    """
    from quantgpt import market_data, universe_service

    assert "full_market" in DEFAULT_PROFILE.benchmark_policy.pairing
    assert "full_market" not in schemas.VALID_UNIVERSES
    assert "full_market" not in market_data.UNIVERSES
    assert "full_market" not in universe_service.INDEX_CODES
    # 请求层的基准白名单也没放开：池不存在时它无处可用（显式请求直接 422，不是 500）
    assert "full_market" not in schemas.VALID_BENCHMARKS


# ------------------------------------------------------------------ 三个入口都接上了


@pytest.mark.parametrize("rel", [
    "quantgpt/routes/backtest_tasks.py",
    "quantgpt/routes/iteration_routes.py",
    "quantgpt/mcp_server.py",
])
def test_every_entry_point_uses_the_single_resolver(rel) -> None:
    from pathlib import Path

    ROOT = Path(__file__).resolve().parents[1]
    source = (ROOT / rel).read_text(encoding="utf-8")
    assert "benchmark_policy import" in source, rel
    assert "resolve_benchmark(" in source, rel
    # 入口自己不再写基准默认值（旧的双默认：请求层 sh000001 / 底层 hs300）
    assert 'benchmark: str = Field("sh000001"' not in source, rel
    assert 'benchmark: str = "hs300"' not in source, rel


def test_backtest_request_no_longer_defaults_to_an_index() -> None:
    from quantgpt.routes import backtest_tasks as bt

    field = bt.AutoBacktestRequest.model_fields["benchmark"]
    assert field.default is None
    req = bt.AutoBacktestRequest(prompt="rank(close)", start_date="2024-01-01", end_date="2024-03-31")
    assert req.benchmark is None


def test_runner_uses_the_resolved_benchmark_and_keeps_historical_params() -> None:
    from quantgpt.routes import backtest_tasks as bt

    req = bt.AutoBacktestRequest(prompt="rank(close)", universe="zz500",
                                start_date="2024-01-01", end_date="2024-03-31")
    task = {"task_id": "t-new", "params": {}}
    assert bt._resolve_benchmark_for_task(task, req, DEFAULT_PROFILE) == ("zz500", SOURCE_PAIRED)
    assert task["params"]["benchmark"] == "zz500"
    assert task["params"]["benchmark_source"] == SOURCE_PAIRED

    # 历史任务 params.benchmark 原值不追溯：照原值跑，不重新配对
    legacy = {"task_id": "t-old", "params": {"benchmark": "sh000001"}}
    assert bt._resolve_benchmark_for_task(legacy, req, DEFAULT_PROFILE) == ("sh000001", SOURCE_EXPLICIT)

    # params 里写了 auto ⇒ 仍按池解析（auto 不是基准名）
    auto_task = {"task_id": "t-auto", "params": {"benchmark": AUTO}}
    assert bt._resolve_benchmark_for_task(auto_task, req, DEFAULT_PROFILE) == ("zz500", SOURCE_PAIRED)


def test_iteration_params_inherit_the_parent_benchmark_as_explicit() -> None:
    """迭代任务的基准 = 父任务 params 里的基准（显式），父任务没有才按池配对。"""
    parent_params = {"universe": "csi1000", "benchmark": "sh000001"}
    assert resolve_benchmark(parent_params["universe"], parent_params["benchmark"]) == ("sh000001", SOURCE_EXPLICIT)

    legacy_parent = {"universe": "csi1000"}
    assert resolve_benchmark(legacy_parent.get("universe"), legacy_parent.get("benchmark")) == ("csi1000", SOURCE_PAIRED)


# ------------------------------------------------------------------ 路由层（全 mock，不跑真实回测）


@pytest.fixture()
def stub_runner(monkeypatch):
    from quantgpt.routes import backtest_tasks as bt

    seen: list = []

    def fake_run(task_id: str, req, user_id: str) -> None:
        seen.append((task_id, req))

    monkeypatch.setattr(bt, "_run_backtest_task", fake_run)
    monkeypatch.setattr(bt, "check_rate_limit", lambda ip: True)
    return seen


async def _submit(client, payload, headers=None):
    resp = await client.post("/api/v1/auto_backtest", json=payload, headers=headers or {})
    assert resp.status_code == 202, resp.text
    from quantgpt.task_store import tasks

    return tasks[resp.json()["task_id"]]["params"]


@pytest.mark.asyncio
async def test_route_without_benchmark_stores_the_paired_benchmark(client, stub_runner) -> None:
    """验收口径：hs300 不传 benchmark ⇒ params.benchmark 就是 hs300（不是 sh000001）。"""
    params = await _submit(client, {"prompt": "rank(close)", "universe": "hs300",
                                    "start_date": "2024-01-01", "end_date": "2024-03-31"})
    assert params["benchmark"] == "hs300"
    assert params["benchmark_source"] == SOURCE_PAIRED
    # 请求里的 None 被解析值覆盖，但其它参数原样保留
    assert params["universe"] == "hs300" and params["prompt"] == "rank(close)"


@pytest.mark.asyncio
async def test_route_with_explicit_benchmark_keeps_it(client, stub_runner) -> None:
    params = await _submit(client, {"prompt": "rank(close)", "universe": "hs300", "benchmark": "sh000001",
                                    "start_date": "2024-01-01", "end_date": "2024-03-31"})
    assert params["benchmark"] == "sh000001"
    assert params["benchmark_source"] == SOURCE_EXPLICIT


@pytest.mark.parametrize(("universe", "want"), sorted(VALID_PAIRS.items()))
@pytest.mark.asyncio
async def test_route_pairs_every_supported_pool(client, stub_runner, universe, want) -> None:
    params = await _submit(client, {"prompt": "rank(close)", "universe": universe,
                                    "start_date": "2024-01-01", "end_date": "2024-03-31"})
    assert params["benchmark"] == want
    assert params["benchmark_source"] == SOURCE_PAIRED


@pytest.mark.asyncio
async def test_route_with_auto_and_null_both_mean_follow_the_pool(client, stub_runner) -> None:
    for payload_benchmark in (AUTO, None):
        params = await _submit(client, {"prompt": "rank(close)", "universe": "zz500",
                                        "benchmark": payload_benchmark,
                                        "start_date": "2024-01-01", "end_date": "2024-03-31"})
        assert params["benchmark"] == "zz500"
        assert params["benchmark_source"] == SOURCE_PAIRED


@pytest.mark.asyncio
async def test_route_rejects_an_unknown_benchmark_name(client, stub_runner) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={
        "prompt": "rank(close)", "universe": "hs300", "benchmark": "not-an-index",
        "start_date": "2024-01-01", "end_date": "2024-03-31"})
    assert resp.status_code == 422
    assert stub_runner == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("payload", "expect"), [
    ({"universe": "full_market"}, "universe"),      # 全市场池还不存在
    ({"universe": "hs300", "benchmark": "full_market"}, "benchmark"),  # 请求层白名单未开放
])
async def test_full_market_is_a_clear_422_not_a_500(client, stub_runner, payload, expect) -> None:
    """T26 真机验收口径：full_market 池未支持时给**可读的 422**，不静默换池/换基准，也不 500。"""
    body = {"prompt": "rank(close)", "start_date": "2023-01-01", "end_date": "2023-03-31", **payload}
    resp = await client.post("/api/v1/auto_backtest", json=body)
    assert resp.status_code == 422, resp.text
    text = resp.text
    assert expect in text and "full_market" in text, text
    assert stub_runner == []  # 没进队列，也没有真的去取基准


@pytest.mark.parametrize("universe", ["small_scale", "csi2000"])
@pytest.mark.asyncio
async def test_unpaired_pools_fall_back_with_warning(client, stub_runner, caplog, universe) -> None:
    """未配对的池（调试池 / csi2000）⇒ fallback + WARNING，不悄悄换成任何别的基准。"""
    with caplog.at_level(logging.WARNING, logger="quantgpt.benchmark_policy"):
        params = await _submit(client, {"prompt": "rank(close)", "universe": universe,
                                        "start_date": "2024-01-01", "end_date": "2024-03-31"})
    assert params["universe"] == universe
    assert params["benchmark"] == "hs300"
    assert params["benchmark_source"] == SOURCE_FALLBACK
    assert any("没有配对的基准" in rec.message for rec in caplog.records), caplog.text


def test_resolve_signature_matches_the_plan() -> None:
    import typing

    sig = inspect.signature(resolve_benchmark)
    assert list(sig.parameters) == ["universe", "requested", "profile"]
    hints = typing.get_type_hints(resolve_benchmark)
    assert hints["return"] == tuple[str, str]
