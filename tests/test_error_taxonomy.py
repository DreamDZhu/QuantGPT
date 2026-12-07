"""T18c C1–C3：业务异常分档（422 / 503 / 未知 500+traceback_id）。

计划：G:/ptrade/reports/计划_业务异常分档映射_v1.md §4.1–§4.2。
核心约束（计划的风险表第一条）：**任意 ValueError 不得被判成 422** ——
`classify()` 只认 isinstance 白名单 + 源码里真实存在的消息短语，其余一律 None。
"""

from __future__ import annotations

import ast
import inspect
import logging
import re
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import pytest

import quantgpt.error_taxonomy as et
import quantgpt.task_executor as te

REPO = Path(__file__).resolve().parents[1]
PKG = REPO / "quantgpt"


# ---------------------------------------------------------------------------
# C1a 类型本身的契约
# ---------------------------------------------------------------------------

def test_each_class_carries_its_http_status_and_code() -> None:
    assert et.InvalidParameterError.http_status == 422
    assert et.InvalidParameterError.code == "business.invalid_param"
    assert et.InsufficientDataError.http_status == 422
    assert et.InsufficientDataError.code == "business.insufficient_data"
    assert et.DataUnavailableError.http_status == 503
    assert et.DataUnavailableError.code == "business.data_unavailable"
    # 决策点 2：数据服务不可用 = 503 + Retry-After: 30（可重试）
    assert et.DataUnavailableError.retryable is True
    assert et.DataUnavailableError.retry_after_seconds == 30
    assert et.RETRY_AFTER_SECONDS == 30
    # 业务类失败（决策点 1）不重试：改输入才有用
    assert et.InvalidParameterError.retryable is False
    assert et.InsufficientDataError.retryable is False


def test_business_error_text_is_bilingual_and_str_exc_is_the_text() -> None:
    exc = et.InsufficientDataError("区间内调仓日不足", "not enough rebalance dates")
    text = exc.user_message()
    assert "区间内调仓日不足" in text
    assert "[EN]" in text and "not enough rebalance dates" in text
    assert str(exc) == text
    assert len(text) <= et.MAX_MESSAGE_CHARS


def test_response_shape_keeps_detail_as_string() -> None:
    exc = et.InvalidParameterError("表达式与池不匹配", "expression does not match the universe")
    payload = exc.to_dict()
    assert isinstance(payload["detail"], str)  # 前端 new Error(detail)，不能是对象
    assert payload["error_code"] == "business.invalid_param"
    assert exc.response_headers() is None  # 422 不带 Retry-After

    gate = et.DataUnavailableError("内存不足", "out of memory")
    assert gate.response_headers() == {"Retry-After": "30"}
    assert gate.to_dict()["error_code"] == "business.data_unavailable"


# ---------------------------------------------------------------------------
# C1b 映射表逐条（每行一例）
# ---------------------------------------------------------------------------

def test_short_range_backtest_maps_to_insufficient_data() -> None:
    """backtest.py:194 —— 短区间就是这个错，原来用户看到「内部错误」。"""
    exc = ValueError("Not enough rebalance dates for backtest")
    classified = et.classify(exc)

    assert isinstance(classified, et.InsufficientDataError)
    assert classified.http_status == 422
    assert classified.code == "business.insufficient_data"
    text = classified.user_message()
    assert "调仓日不足" in text
    assert "holding_period" in text  # 必须带可执行的修正建议
    assert "Not enough rebalance dates" in text  # 原文没被吞掉
    assert classified.cause is exc


def test_quantile_group_failure_maps_to_insufficient_data() -> None:
    exc = ValueError("Could not form enough quantile groups")
    classified = et.classify(exc)
    assert isinstance(classified, et.InsufficientDataError)
    assert "分组数不足" in classified.user_message()


def test_no_valid_values_maps_to_insufficient_data() -> None:
    """pit_fundamentals 的 no_valid_values 文案（plain ValueError 形态也要能归）。"""
    exc = ValueError("指标 roe_ttm 对请求的 300 只票在 20240101..20240630 没有任何有效值")
    classified = et.classify(exc)
    assert isinstance(classified, et.InsufficientDataError)
    assert "没有任何有效值" in classified.user_message()


def test_empty_market_data_maps_to_insufficient_data() -> None:
    """schemas.fetch_market_data 的「未获取到行情数据」。"""
    exc = ValueError("未获取到行情数据")
    classified = et.classify(exc)
    assert isinstance(classified, et.InsufficientDataError)
    assert classified.code == "business.insufficient_data"


@pytest.mark.parametrize("module_name, attr", et.SERVICE_UNAVAILABLE_MODULES)
def test_data_service_errors_map_to_503_data_unavailable(module_name, attr) -> None:  # noqa: ANN001
    import importlib

    cls = getattr(importlib.import_module(module_name), attr)
    exc = cls("上游返回空成分表")
    classified = et.classify(exc)

    assert isinstance(classified, et.DataUnavailableError)
    assert classified.http_status == 503
    assert classified.retryable is True
    assert classified.response_headers() == {"Retry-After": "30"}
    assert "请稍后重试" in classified.user_message()


def test_fundamental_field_gap_stays_422_with_original_text() -> None:
    """T15 的语义不动：字段/口径缺口是确定性失败，文案就是原文。"""
    from quantgpt.pit_fundamentals import FundamentalDataUnavailable

    original = "基本面字段不可用：roe（本地 PIT 面板未就绪）\n[EN] Fundamental data unavailable: roe"
    classified = et.classify(FundamentalDataUnavailable(original))

    assert isinstance(classified, et.InvalidParameterError)
    assert classified.http_status == 422
    assert classified.user_message() == original


def test_business_error_is_passed_through_unchanged() -> None:
    made = et.InsufficientDataError("已经归过档了", "already classified")
    assert et.classify(made) is made


# ---------------------------------------------------------------------------
# C1c 未知异常必须不是 None（真 bug 不能被标成用户错误）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "exc",
    [
        ValueError("some pandas bug"),
        ValueError("could not convert string to float: 'x'"),
        ValueError("time data '2024-13-45' does not match format '%Y-%m-%d'"),
        ValueError("The truth value of a Series is ambiguous"),
        KeyError("factor_value"),
        IndexError("index out of range"),
        TypeError("unsupported operand type(s) for /: 'NoneType' and 'int'"),
        ZeroDivisionError("division by zero"),
        AttributeError("'NoneType' object has no attribute 'get'"),
        RuntimeError("engine exploded"),
        SyntaxError("unexpected EOF"),
    ],
)
def test_unknown_exceptions_are_not_classified(exc: BaseException) -> None:
    assert et.classify(exc) is None


def test_memory_and_worker_classes_are_left_to_t18b() -> None:
    """内存/进程池类归因是 T18b 的，本模块不抢：一律 None。"""
    assert et.classify(MemoryError()) is None
    assert et.classify(ValueError("numpy._core._exceptions._ArrayMemoryError: Unable to allocate 1.11 MiB")) is None
    assert et.classify(ValueError("OpenBLAS error: Memory allocation still failed after 2 retries")) is None
    assert et.classify(BrokenProcessPool("pool died")) is None
    assert et.classify(te.WorkerCrashError("worker 崩了")) is None


def test_classify_is_pure_and_does_not_mutate_the_exception() -> None:
    exc = ValueError("Not enough rebalance dates for backtest")
    before = str(exc)
    first = et.classify(exc)
    second = et.classify(exc)
    assert str(exc) == before
    assert first is not None and second is not None
    assert first.user_message() == second.user_message()


def test_whitelist_phrases_are_grounded_in_the_sources_that_raise_them() -> None:
    """白名单短语必须能在真实抛出处 grep 到（防止「凭想象加一条 422」）。"""
    haystacks: dict[str, str] = {}
    for path in PKG.rglob("*.py"):
        if path.name == "error_taxonomy.py":
            continue
        haystacks[path.name] = path.read_text(encoding="utf-8")

    for phrase in et.known_phrases():
        assert any(phrase in text for text in haystacks.values()), (
            f"白名单短语 {phrase!r} 在源码里找不到抛出点，不能进分档表"
        )


def test_service_unavailable_whitelist_types_actually_exist() -> None:
    import importlib

    for module_name, attr in (*et.SERVICE_UNAVAILABLE_MODULES, *et.DETERMINISTIC_FIELD_TYPES):
        mod = importlib.import_module(module_name)
        assert hasattr(mod, attr), f"{module_name}.{attr} 不存在，白名单条目失效"


# ---------------------------------------------------------------------------
# C2 describe_task_exception：业务档 → 内存 → None
# ---------------------------------------------------------------------------

def test_describe_uses_the_business_text_first() -> None:
    text = te.describe_task_exception(ValueError("Not enough rebalance dates for backtest"))
    assert text is not None
    assert "调仓日不足" in text
    assert "内部错误" not in text


def test_memory_text_is_unchanged_by_the_taxonomy(monkeypatch) -> None:
    """T18b 的内存文案一个字符都不能变（tests/test_task_executor_recovery.py 也在守这条）。"""
    import quantgpt.memory_guard as mg

    monkeypatch.setattr(mg, "available_memory_mb", lambda: 120.0)
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")
    exc = ValueError("numpy._core._exceptions._ArrayMemoryError: Unable to allocate 1.11 MiB for an array")
    text = te.describe_task_exception(exc)

    assert text is not None
    assert "回测内存不足" in text
    assert "ArrayMemoryError" in text
    assert "120" in text and "1500" in text
    assert "[EN]" in text


def test_describe_still_returns_none_for_unknowable_errors() -> None:
    assert te.describe_task_exception(ValueError("some pandas bug")) is None
    assert te.describe_task_exception(KeyError("x")) is None


def test_describe_task_exception_order_is_business_then_memory() -> None:
    src = inspect.getsource(te.describe_task_exception)
    tree = ast.parse(src)
    order = [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in {"describe_business_error", "is_memory_error"}
    ]
    assert order == ["describe_business_error", "is_memory_error"], order


# ---------------------------------------------------------------------------
# traceback_id / 通用文案 / error_code 词表
# ---------------------------------------------------------------------------

def test_traceback_ids_are_8_hex_and_unique() -> None:
    ids = {et.new_traceback_id() for _ in range(200)}
    assert len(ids) == 200
    for tid in ids:
        assert re.fullmatch(r"[0-9a-f]{8}", tid)


def test_internal_error_text_quotes_the_same_id() -> None:
    tid = et.new_traceback_id()
    text = et.internal_error_text(tid)
    assert "内部错误" in text and tid in text
    assert "[EN]" in text and tid in text
    assert len(text) <= et.MAX_MESSAGE_CHARS


def test_runtime_error_code_vocabulary() -> None:
    assert et.runtime_error_code(ValueError("Not enough rebalance dates for backtest")) == "business.insufficient_data"
    assert et.runtime_error_code(et.DataUnavailableError("闸门", "gate")) == "business.data_unavailable"
    assert et.runtime_error_code(ValueError("some pandas bug")) == "internal"
    assert et.runtime_error_code(MemoryError()) == "memory"
    assert et.runtime_error_code(BrokenProcessPool("x")) == "worker_crash"
    assert et.runtime_error_code(te.WorkerCrashError("x")) == "worker_crash"
    assert et.runtime_error_code(
        te.WorkerCrashError("x", cause=ValueError("cannot allocate memory"))
    ) == "memory"


# ---------------------------------------------------------------------------
# HTTP 层：BusinessError → 422 / 503+Retry-After
# ---------------------------------------------------------------------------

def test_business_error_handler_is_registered_on_the_real_app() -> None:
    from quantgpt.api_server import app

    registered = [
        handler for exc_type, handler in app.exception_handlers.items()
        if getattr(exc_type, "__name__", "") == "BusinessError"
    ]
    assert registered, "BusinessError 处理器没有注册到 app"
    assert getattr(registered[0], "__name__", "") == "business_error_handler"


@pytest.mark.asyncio
async def test_real_app_returns_422_and_503_for_business_errors(client) -> None:
    """走真实 app：临时挂两条路由，验证状态码/头/detail 形状，然后摘掉（不污染共享 app）。

    注意 app 末尾有 SPA 的 `/{full_path:path}` catch-all，路由按顺序匹配 ——
    新路由必须插到最前面才可达。
    """
    from quantgpt.api_server import app

    async def _boom422():
        from quantgpt.error_taxonomy import classify

        business = classify(ValueError("Not enough rebalance dates for backtest"))
        assert business is not None
        raise business

    async def _boom503():
        from quantgpt.admission import require_admission

        require_admission(threshold_mb=999999)

    temp_paths = ["/api/v1/__t18c_422", "/api/v1/__t18c_503"]
    created = []
    for path, endpoint in zip(temp_paths, (_boom422, _boom503)):
        app.router.add_api_route(path, endpoint, methods=["GET"])
        created.extend(r for r in app.router.routes if getattr(r, "path", None) == path)
    for index, route in enumerate(created):
        app.router.routes.remove(route)
        app.router.routes.insert(index, route)

    try:
        resp422 = await client.get("/api/v1/__t18c_422")
        resp503 = await client.get("/api/v1/__t18c_503")
    finally:
        for route in created:
            if route in app.router.routes:
                app.router.routes.remove(route)
        assert not [r for r in app.router.routes if getattr(r, "path", None) in temp_paths]

    assert resp422.status_code == 422, resp422.text
    body422 = resp422.json()
    assert isinstance(body422["detail"], str)
    assert "调仓日不足" in body422["detail"]
    assert body422["error_code"] == "business.insufficient_data"
    assert "retry-after" not in {k.lower() for k in resp422.headers}

    assert resp503.status_code == 503, resp503.text
    assert resp503.headers.get("retry-after") == "30"
    assert "内存" in resp503.json()["detail"]
    assert resp503.json()["error_code"] == "business.data_unavailable"


# ---------------------------------------------------------------------------
# C3 任务面：task.error 可读 + error_code + traceback_id（仍是字符串）
# ---------------------------------------------------------------------------

@pytest.fixture()
def stub_task_runner(monkeypatch, tmp_path):
    """把 _run_backtest_task 的外部依赖全桩掉，只留下真实失败分支。"""
    import pandas as pd

    import quantgpt.routes.backtest_tasks as bt
    from quantgpt.task_store import tasks

    class _RaisingFuture:
        def __init__(self, exc: BaseException) -> None:
            self._exc = exc

        def result(self, timeout=None):
            raise self._exc

    class _StubExecutor:
        def __init__(self, exc: BaseException) -> None:
            self.exc = exc
            self.submitted = 0

        def submit_cpu_work(self, fn, *args, **kwargs):
            self.submitted += 1
            return _RaisingFuture(self.exc)

    class _Fetcher:
        def fetch_stocks(self, codes, start, end):
            idx = pd.bdate_range(start, end)
            return pd.DataFrame({"trade_date": idx, "code": [codes[0]] * len(idx),
                                 "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0,
                                 "volume": 1000, "amount": 1000.0})

    executor = _StubExecutor(ValueError("Not enough rebalance dates for backtest"))
    monkeypatch.setattr(bt, "get_executor", lambda: executor)
    monkeypatch.setattr(bt, "fetch_universe_market_data",
                        lambda universe, start, end, *, rolling: (
                            _Fetcher().fetch_stocks(["600000.SH"], start, end), ["600000.SH"]))
    monkeypatch.setattr(bt, "persist_task_to_db", lambda *a, **k: None)
    monkeypatch.setattr(bt, "_user_report_dir", lambda user_id: tmp_path)
    monkeypatch.setattr(bt, "fetch_benchmark_returns", lambda *a, **k: None)
    tasks.clear()
    yield bt, executor, tasks
    tasks.clear()


def _run_failing_task(bt, tasks, task_id: str) -> dict:
    req = bt.AutoBacktestRequest(prompt="rank(close/ts_mean(close,20))", universe="hs300",
                                 start_date="2014-01-02", end_date="2014-01-10")
    tasks[task_id] = {"task_id": task_id, "user_id": "u1", "status": "pending",
                      "cancelled": False, "params": {}, "created_at": 0.0, "is_guest": True}
    tmp_dir = Path(bt.__file__).resolve().parent.parent.parent / "data" / "tmp"
    try:
        bt._run_backtest_task(task_id, req, "u1")
        return dict(tasks[task_id])
    finally:
        tasks.pop(task_id, None)
        for litter in tmp_dir.glob(f"bt_{task_id}*"):
            litter.unlink(missing_ok=True)


def test_short_range_task_error_says_调仓日不足_and_carries_error_code(stub_task_runner) -> None:
    bt, _executor, tasks = stub_task_runner
    task = _run_failing_task(bt, tasks, "t18cshort0")

    assert task["status"] == "failed"
    assert isinstance(task["error"], str)  # 前端读的是字符串，形状不能变
    assert "调仓日不足" in task["error"]
    assert "内部错误" not in task["error"]
    assert "holding_period" in task["error"]
    assert task["error_code"] == "business.insufficient_data"
    assert len(task["error"]) <= et.MAX_MESSAGE_CHARS


def test_unknown_failure_keeps_generic_text_but_gets_a_traceback_id(stub_task_runner, monkeypatch, caplog) -> None:
    bt, executor, tasks = stub_task_runner
    executor.exc = KeyError("factor_value")  # 换成未归因的真 bug

    with caplog.at_level(logging.ERROR):
        task = _run_failing_task(bt, tasks, "t18cunkn0n")

    assert task["status"] == "failed"
    assert task["error_code"] == "internal"
    assert "内部错误" in task["error"]
    traceback_id = task["traceback_id"]
    assert re.fullmatch(r"[0-9a-f]{8}", traceback_id)
    # 计划 §4.4：日志与任务对象用同一个编号，用户给出编号就能定位日志
    assert any(traceback_id in record.getMessage() for record in caplog.records)


def test_business_hit_is_logged_with_error_code_for_audit(stub_task_runner, caplog) -> None:
    bt, _executor, tasks = stub_task_runner
    with caplog.at_level(logging.INFO):
        task = _run_failing_task(bt, tasks, "t18caudit0")

    assert task["error_code"] == "business.insufficient_data"
    hits = [r.getMessage() for r in caplog.records
            if "error_code=business.insufficient_data" in r.getMessage()]
    assert hits, "分档命中必须留审计日志（计划 §4.4）"
    assert "t18caudit0" in hits[0]
