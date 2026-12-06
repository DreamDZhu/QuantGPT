"""T18c C4–C5：内存准入收口（4 个 HTTP 入口 + MCP 4 处）+ AST 防回归。

计划：G:/ptrade/reports/计划_业务异常分档映射_v1.md §4.3。
决策点 3 已定：MCP 也纳入闸门，阈值单独用 ``QUANTGPT_MCP_MIN_FREE_MEM_MB``（默认 400MB）。

最后一节是**防回归**：任何 `submit_cpu_work` 调用点都必须被某个已登记的入口闸门覆盖，
新增文件/新增入口没登记就测试红（C5 的反证：注释掉一处 require_admission 必须红）。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import quantgpt.admission as adm
import quantgpt.mcp_errors as me
import quantgpt.memory_guard as mg
from quantgpt.error_taxonomy import DataUnavailableError

REPO = Path(__file__).resolve().parents[1]
PKG = REPO / "quantgpt"


def _low_memory(monkeypatch, mb: float) -> None:
    monkeypatch.setattr(mg, "available_memory_mb", lambda: mb)


# ---------------------------------------------------------------------------
# C4a 阈值：HTTP 用旧变量，MCP 用自己的 400MB（决策点 3）
# ---------------------------------------------------------------------------

def test_mcp_threshold_defaults_to_400mb(monkeypatch) -> None:
    monkeypatch.delenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", raising=False)
    assert adm.DEFAULT_MCP_MIN_FREE_MEM_MB == 400
    assert adm.mcp_min_free_mem_mb() == 400
    assert adm.admission_threshold_mb("mcp") == 400


def test_mcp_threshold_is_configurable_and_tolerant_of_junk(monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", "700")
    assert adm.mcp_min_free_mem_mb() == 700
    monkeypatch.setenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", "not-a-number")
    assert adm.mcp_min_free_mem_mb() == 400
    monkeypatch.setenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", "-1")
    assert adm.mcp_min_free_mem_mb() == 400
    monkeypatch.setenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", "0")
    assert adm.mcp_min_free_mem_mb() == 0  # 0 = 显式关闭


def test_http_threshold_still_reads_the_old_variable(monkeypatch) -> None:
    monkeypatch.delenv("QUANTGPT_MIN_FREE_MEM_MB", raising=False)
    assert adm.admission_threshold_mb() == mg.DEFAULT_MIN_FREE_MEM_MB
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "900")
    assert adm.admission_threshold_mb() == 900
    # MCP 变量不影响 HTTP 通道（两个阈值互不串门）
    monkeypatch.setenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", "10")
    assert adm.admission_threshold_mb() == 900


def test_mcp_channel_is_looser_than_http(monkeypatch) -> None:
    """决策点 3 的实质：500MB 可用时 HTTP 拒、MCP 放（小批量不被误伤）。"""
    _low_memory(monkeypatch, 500.0)
    monkeypatch.delenv("QUANTGPT_MIN_FREE_MEM_MB", raising=False)
    monkeypatch.delenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", raising=False)

    with pytest.raises(DataUnavailableError) as http_block:
        adm.require_admission()
    assert http_block.value.http_status == 503

    assert adm.require_admission(channel="mcp") is None  # 500 > 400

    _low_memory(monkeypatch, 200.0)  # 200 < 400：MCP 也拒
    with pytest.raises(DataUnavailableError) as mcp_block:
        adm.require_admission(channel="mcp")
    assert mcp_block.value.retryable is True
    assert mcp_block.value.response_headers() == {"Retry-After": "30"}
    details = mcp_block.value.details
    assert details["channel"] == "mcp"
    assert details["threshold_mb"] == 400
    assert details["threshold_env"] == "QUANTGPT_MCP_MIN_FREE_MEM_MB"
    assert "QUANTGPT_MCP_MIN_FREE_MEM_MB" in mcp_block.value.user_message()


# ---------------------------------------------------------------------------
# C4b require_admission 的放行/拒绝边界（与 memory_guard 一致）
# ---------------------------------------------------------------------------

def test_admission_blocks_below_threshold(monkeypatch) -> None:
    _low_memory(monkeypatch, 900.0)
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")
    with pytest.raises(DataUnavailableError) as exc:
        adm.require_admission()
    text = exc.value.user_message()
    assert exc.value.http_status == 503
    assert "内存" in text and "[EN]" in text
    assert "900" in text and "1500" in text
    assert len(text) <= 500


def test_admission_allows_above_threshold(monkeypatch) -> None:
    _low_memory(monkeypatch, 8000.0)
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")
    assert adm.require_admission() is None


def test_admission_allows_when_memory_cannot_be_measured(monkeypatch) -> None:
    monkeypatch.setattr(mg, "available_memory_mb", lambda: None)
    assert adm.require_admission() is None
    assert adm.require_admission(channel="mcp") is None


def test_admission_can_be_disabled(monkeypatch) -> None:
    _low_memory(monkeypatch, 1.0)
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "0")
    monkeypatch.setenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", "0")
    assert adm.require_admission() is None
    assert adm.require_admission(channel="mcp") is None


def test_explicit_threshold_overrides_channel_default(monkeypatch) -> None:
    _low_memory(monkeypatch, 600.0)
    with pytest.raises(DataUnavailableError):
        adm.require_admission(threshold_mb=999)
    assert adm.require_admission(threshold_mb=100) is None


# ---------------------------------------------------------------------------
# C4c 四个 HTTP 入口：内存不足一律 503 + Retry-After: 30
# ---------------------------------------------------------------------------

COMPARE_PAYLOAD = {
    "factors": [{"expression": "rank(close)"}, {"expression": "rank(ts_mean(close,20))"}],
    "universe": "hs300", "start_date": "2024-01-01", "end_date": "2024-03-31",
}
COMPOSITE_PAYLOAD = {
    "factors": [{"expression": "rank(close)", "weight": 1.0}, {"expression": "rank(volume)", "weight": 1.0}],
    "universe": "hs300", "start_date": "2024-01-01", "end_date": "2024-03-31",
}
ITERATE_PAYLOAD = {"n_candidates": 2}

HTTP_GATE_ENDPOINTS = [
    ("/api/v1/auto_backtest", {"prompt": "rank(close)", "start_date": "2024-01-01", "end_date": "2024-03-31"}),
    ("/api/v1/compare-factors", COMPARE_PAYLOAD),
    ("/api/v1/composite-backtest", COMPOSITE_PAYLOAD),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("path,payload", HTTP_GATE_ENDPOINTS)
async def test_http_entries_return_503_with_retry_after(path, payload, client, auth_headers, monkeypatch) -> None:  # noqa: ANN001
    _low_memory(monkeypatch, 300.0)
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")

    resp = await client.post(path, json=payload, headers=auth_headers)

    assert resp.status_code == 503, resp.text
    assert resp.headers.get("retry-after") == "30"
    assert "内存" in resp.text and "[EN]" in resp.text
    assert resp.json()["error_code"] == "business.data_unavailable"
    from quantgpt.task_store import tasks

    assert tasks == {}  # 闸门在任务之前：不建任务也不进队列


@pytest.fixture()
def completed_parent():
    """内存里放一条已完成的父任务（iterate 的先决条件）。

    `created_at` 必须是现在：cleanup_tasks() 会把过期任务从内存里清掉，
    用 0.0 会让后面的请求 404（真实踩过）。
    """
    import time

    from quantgpt.auth import _DEV_USER_ID
    from quantgpt.task_store import tasks

    parent_id = "t18cparent01"
    tasks[parent_id] = {
        "task_id": parent_id, "user_id": str(_DEV_USER_ID), "status": "completed",
        "params": {}, "expression": "rank(close)",
        "result": {"params": {"universe": "hs300", "benchmark": "hs300"}},
        "created_at": time.time(),
    }
    yield parent_id
    tasks.clear()


@pytest.mark.asyncio
async def test_iterate_entry_returns_503_with_retry_after(client, auth_headers, monkeypatch, completed_parent) -> None:
    _low_memory(monkeypatch, 300.0)
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")

    resp = await client.post(f"/api/v1/tasks/{completed_parent}/iterate", json=ITERATE_PAYLOAD, headers=auth_headers)

    assert resp.status_code == 503, resp.text
    assert resp.headers.get("retry-after") == "30"
    assert "内存" in resp.text
    from quantgpt.task_store import tasks

    assert list(tasks) == [completed_parent]  # 没有迭代任务被创建


@pytest.mark.asyncio
async def test_http_entries_are_untouched_when_memory_is_healthy(client, auth_headers, monkeypatch, completed_parent) -> None:
    """闸门只挡内存不足的新任务：健康内存下的 202 路径一个字节都不能变。"""
    import quantgpt.routes.composite as composite_routes
    import quantgpt.routes.iteration_routes as iteration_routes
    from quantgpt.task_store import tasks

    started: list[str] = []
    monkeypatch.setattr(composite_routes, "_run_composite_task", lambda *a, **k: started.append("composite"))
    monkeypatch.setattr(iteration_routes, "_run_iteration_task", lambda *a, **k: started.append("iteration"))
    _low_memory(monkeypatch, 9000.0)

    composite = await client.post("/api/v1/composite-backtest", json=COMPOSITE_PAYLOAD, headers=auth_headers)
    iterate = await client.post(f"/api/v1/tasks/{completed_parent}/iterate", json=ITERATE_PAYLOAD, headers=auth_headers)

    assert composite.status_code == 202, composite.text
    assert iterate.status_code == 202, iterate.text
    assert started == ["composite", "iteration"]
    assert completed_parent not in tasks or tasks[completed_parent]["status"] == "completed"


def test_comparison_and_composite_and_iteration_modules_import_the_gate() -> None:
    """闸门必须能在这些模块里被调用（AST 层再查一次函数级覆盖）。"""
    for rel in ("routes/comparison.py", "routes/composite.py", "routes/iteration_routes.py", "routes/backtest_tasks.py"):
        tree = ast.parse((PKG / rel).read_text(encoding="utf-8"))
        imported = any(
            (isinstance(node, ast.ImportFrom) and node.module == "admission"
             and any(alias.name == "require_admission" for alias in node.names))
            for node in ast.walk(tree)
        )
        assert imported, f"{rel} 没有 import require_admission"


# ---------------------------------------------------------------------------
# C4d MCP：闸门在 submit_cpu_work 之前；失败转统一错误形状
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_backtest_core_is_gated_before_it_submits(monkeypatch) -> None:
    import pandas as pd

    import quantgpt.mcp_server as mcp

    df = pd.DataFrame({"trade_date": pd.bdate_range("2024-01-01", "2024-02-01"),
                       "stock_code": "600000.SH", "open": 1.0, "high": 1.1, "low": 0.9,
                       "close": 1.0, "volume": 1000, "amount": 1000.0})
    monkeypatch.setattr(mcp, "_fetch_data_for_market", lambda *a, **k: (df, ["600000.SH"]))
    monkeypatch.setattr(mcp, "_enrich_with_fundamentals", lambda *a, **k: df)

    class _NeverSubmit:
        def submit_cpu_work(self, *args, **kwargs):
            raise AssertionError("闸门没过就不该把任务塞进进程池")

    monkeypatch.setattr(mcp, "get_executor", lambda: _NeverSubmit())
    _low_memory(monkeypatch, 100.0)
    monkeypatch.setenv("QUANTGPT_MCP_MIN_FREE_MEM_MB", "400")

    with pytest.raises(DataUnavailableError) as exc:
        await mcp._execute_backtest_core(
            "rank(close)", universe="small_scale", start_date="2024-01-01", end_date="2024-02-01",
            n_groups=5, holding_period=5, benchmark_name="hs300", benchmark_source="paired",
        )

    # 工具层的统一错误形状（MCP 客户端读的就是这些字段）
    payload = json.loads(me.error_json(exc.value, "run_backtest"))
    assert payload["error_code"] == "data_unavailable"
    assert payload["retryable"] is True
    assert payload["stage"] == "run_backtest"
    assert payload["details"]["business_error_code"] == "business.data_unavailable"
    assert "内存" in payload["error"]
    # 批跑器不重试它（确定性拒绝，重试只是白烧一次）
    assert me.is_transient(payload) is False


def test_business_422_maps_to_validation_for_mcp() -> None:
    from quantgpt.error_taxonomy import InsufficientDataError

    payload = me.classify_exception(InsufficientDataError("调仓日不足", "not enough rebalance dates"), "batch_item")
    assert payload["error_code"] == "validation"
    assert payload["retryable"] is False


def test_check_memory_admission_still_works_without_arguments() -> None:
    """旧调用方式（无参数）不能被我加的第二参数破坏——HTTP 面原来就这么调。"""
    import inspect

    signature = inspect.signature(mg.check_memory_admission)
    param = signature.parameters["threshold_mb"]
    assert param.default is None
    allowed, _available, threshold = mg.check_memory_admission()
    assert allowed is True and threshold == mg.min_free_mem_mb()


# ---------------------------------------------------------------------------
# C5 AST 防回归：submit_cpu_work 调用点必须被已登记的入口闸门覆盖
# ---------------------------------------------------------------------------

#: 显式登记的入口模块（自己必须调用 require_admission）
GATE_MODULES: dict[str, tuple[str, ...]] = {
    "routes/backtest_tasks.py": ("auto_backtest",),
    "routes/comparison.py": ("compare_factors",),
    "routes/composite.py": ("composite_backtest", "factor_attribution", "factor_correlation"),
    "routes/iteration_routes.py": ("iterate_task",),
    # MCP 四处（决策点 3）：回测核心 / 反过拟合 / 滚动验证 / 截面值计算
    "mcp_server.py": ("_execute_backtest_core", "run_anti_overfit", "run_rolling_validation", "compute_factor_values"),
}

#: 自己就投 CPU 任务的入口模块（其余投 CPU 的模块必须是下面的委托模块）
DIRECT_SUBMIT_MODULES: frozenset[str] = frozenset(
    rel for rel in ("routes/backtest_tasks.py", "routes/comparison.py", "mcp_server.py")
)

#: 自己不开入口、由入口模块的闸门兜住的委托模块（新增必须在这里登记，否则测试红）
DELEGATING_MODULES: dict[str, str] = {
    "composite.py": "routes/composite.py",
    "attribution.py": "routes/composite.py",
    "iteration.py": "routes/iteration_routes.py",
}


def _scan_module(rel_path: str) -> dict:
    """返回该模块的 submit_cpu_work 调用点、含 require_admission 的函数、每个函数引用到的名字。"""
    tree = ast.parse((PKG / rel_path).read_text(encoding="utf-8"))

    submissions: list[tuple[str, int]] = []
    gated_functions: set[str] = set()
    referenced: dict[str, set[str]] = {}
    defined: set[str] = set()

    def _calls_of(node: ast.AST) -> list[ast.Call]:
        return [n for n in ast.walk(node) if isinstance(n, ast.Call)]

    def _is_submit(call: ast.Call) -> bool:
        return isinstance(call.func, ast.Attribute) and call.func.attr == "submit_cpu_work"

    def _is_gate(call: ast.Call) -> bool:
        return isinstance(call.func, ast.Name) and call.func.id == "require_admission"

    def _visit(func: ast.FunctionDef | ast.AsyncFunctionDef, prefix: str) -> None:
        name = f"{prefix}{func.name}"
        defined.add(name)
        calls = _calls_of(func)
        for call in calls:
            if _is_submit(call):
                submissions.append((name, call.lineno))
        if any(_is_gate(call) for call in calls):
            gated_functions.add(name)
        referenced[name] = {node.id for node in ast.walk(func) if isinstance(node, ast.Name)}
        for child in ast.iter_child_nodes(func):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit(child, f"{name}.")

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _visit(node, "")
            continue
        for call in _calls_of(node):
            if _is_submit(call):
                submissions.append(("<module>", call.lineno))
        if any(_is_gate(call) for call in _calls_of(node)):
            gated_functions.add("<module>")

    return {"submissions": submissions, "gated": gated_functions, "referenced": referenced, "defined": defined}


def _covered_by_gated_caller(scan: dict, submit_func: str) -> bool:
    """该函数被某个已过闸门的函数按名字引用（`threading.Thread(target=_run_backtest_task)` 这种形态）。"""
    bare = submit_func.rsplit(".", 1)[-1]
    return any(
        owner in scan["gated"] and (bare in refs or submit_func in refs)
        for owner, refs in scan["referenced"].items()
    )


def _all_modules() -> list[str]:
    return sorted(
        str(path.relative_to(PKG)).replace("\\", "/")
        for path in PKG.rglob("*.py")
    )


def test_scan_finds_the_known_submit_sites() -> None:
    """先证明扫描器本身能找到全部 9 个已知调用点（扫描器坏了比缺闸门更危险）。"""
    found = {
        rel: _scan_module(rel)["submissions"]
        for rel in _all_modules()
        if _scan_module(rel)["submissions"]
    }
    # 自己投 CPU 的模块 = 直接登记的 3 个入口模块 + 3 个委托模块
    expected_modules = DIRECT_SUBMIT_MODULES | set(DELEGATING_MODULES)
    assert set(found) == expected_modules, (
        "submit_cpu_work 调用点分布变了：新增/消失的模块必须先在 GATE_MODULES / DELEGATING_MODULES 里登记"
        f"（实际：{sorted(found)}）"
    )
    total = sum(len(v) for v in found.values())
    assert total == 9, f"已登记 9 个 submit_cpu_work 调用点，实际 {total}：{found}"


def _is_gated(scan: dict, entry: str) -> bool:
    """入口自己调用 require_admission 才算过闸门；它内部的闭包（如 compute_factor_values._compute）也算。"""
    return entry in scan["gated"] or any(name.startswith(f"{entry}.") for name in scan["gated"])


def test_every_submit_site_is_covered_by_a_registered_gate() -> None:
    """C5 的核心：每个投 CPU 的函数要么自己（或它的闭包）过闸门，
    要么由同模块里已过闸门的调用方带起来；委托模块由其入口兜住。"""
    problems: list[str] = []

    for rel, gate_holders in GATE_MODULES.items():
        scan = _scan_module(rel)
        for required in gate_holders:
            if not _is_gated(scan, required):
                problems.append(f"{rel}: 入口 {required} 没有 require_admission 调用")

    for rel in _all_modules():
        scan = _scan_module(rel)
        if not scan["submissions"]:
            continue
        if rel in DELEGATING_MODULES:
            holder = DELEGATING_MODULES[rel]
            holder_scan = _scan_module(holder)
            if not any(_is_gated(holder_scan, entry) for entry in GATE_MODULES[holder]):
                problems.append(f"{rel} 委托给 {holder}，但 {holder} 的入口没有 require_admission")
            continue
        if rel not in DIRECT_SUBMIT_MODULES:
            problems.append(
                f"{rel}: 出现 submit_cpu_work 但未登记闸门（必须写进 GATE_MODULES 或 DELEGATING_MODULES）"
            )
            continue
        for func_name, lineno in scan["submissions"]:
            bare = func_name.rsplit(".", 1)[-1]
            if _is_gated(scan, func_name) or _is_gated(scan, bare) or _covered_by_gated_caller(scan, func_name):
                continue
            problems.append(f"{rel}:{lineno} 函数 {func_name} 投了 CPU 任务但没有闸门覆盖")

    assert not problems, "闸门覆盖回归：\n" + "\n".join(problems)


def test_background_runners_are_spawned_by_gated_entries() -> None:
    """后台执行函数（_run_backtest_task / _run_composite_task / _run_iteration_task）必须由
    已过闸门的入口起线程 —— 这条链断掉（改名、换入口）就等于闸门被绕过。"""
    pairs = [
        ("routes/backtest_tasks.py", "_run_backtest_task", "auto_backtest"),
        ("routes/composite.py", "_run_composite_task", "composite_backtest"),
        ("routes/iteration_routes.py", "_run_iteration_task", "iterate_task"),
    ]
    for rel, runner, entry in pairs:
        scan = _scan_module(rel)
        assert runner in scan["defined"], f"{rel}: 后台执行函数 {runner} 不见了（改名/删除要同步改这里）"
        assert _is_gated(scan, entry), f"{rel}: 入口 {entry} 缺闸门"
        assert runner in scan["referenced"].get(entry, set()), (
            f"{rel}: 入口 {entry} 不再引用 {runner}（线程目标换函数 = 闸门被绕过）"
        )
