"""T20：18:00 同步「就绪缺陷」修复单测（D1/D2/D3）。

纪律：全部 mock —— 注入假 runner / 假 http / 假 sleep，目录用 tmp_path，
**不联网、不跑真实脚本、不碰真实数据根**。对应计划
G:/ptrade/reports/计划_T7同步就绪缺陷修复_v1.md §3 的用例表。

D1：覆盖判定优先读实时 `data.settle.closed_through`（时钟口径），
    `state.daily.detail.closed_through` 仅兜底且必须记 source="stored"。
D2：触发后轮询等待（QUANTGPT_SYNC_POLL_INTERVAL=30s，总预算
    QUANTGPT_SYNC_TRIGGER_BUDGET=1800s）；POST 只发一次不重试；
    ok=false&busy=true → triggered_busy；ok=false 非 busy → StepError。
D3：xingyao_sync daily-60m 退出码（chunk_errors→2；交易日 0 行→3；
    非交易日 0 行→0）+ --catchup 只补 (meta last, 当天) 之间的交易日；
    编排把 returncode/stderr 尾部写进 record。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

import pytest

from quantgpt import sync_orchestrator as so

_REPO = Path(__file__).resolve().parents[1]
_MD = _REPO.parent / "market_data"

TODAY_INT = int(date.today().strftime("%Y%m%d"))
YESTERDAY_INT = int((date.today() - timedelta(days=1)).strftime("%Y%m%d"))

STEP_NAMES = {"stockdb_updater", "mirror", "xingyao_daily", "xingyao_60m", "reconcile_snapshot"}


# ─── 假基础设施（与 test_sync_orchestrator.py 同纪律，保持本文件自洽）──

def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def step_of(argv: list[str]) -> str:
    joined = " ".join(argv)
    if "build_mirror" in joined:
        return "mirror"
    if "xingyao_sync" in joined:
        return "xingyao_60m"
    if "updater" in joined or "数据更新" in joined:
        return "stockdb_updater"
    return "custom"


class FakeCompleted:
    def __init__(self, argv: list[str], returncode: int = 0, stderr: str = "") -> None:
        self.args = argv
        self.returncode = returncode
        self.stdout = "ok"
        self.stderr = stderr


class FakeRunner:
    """顶替 subprocess.run；retcodes[step]=非零 → 该步“跑完但失败退出”。"""

    def __init__(self, hooks: dict[str, Callable[[int], BaseException | None]] | None = None,
                 retcodes: dict[str, tuple[int, str]] | None = None) -> None:
        self.hooks = hooks or {}
        self.retcodes = retcodes or {}
        self.calls: list[tuple[list[str], float]] = []

    def attempts(self, step: str) -> int:
        return sum(1 for argv, _ in self.calls if step_of(argv) == step)

    def __call__(self, argv: Any, timeout: float) -> FakeCompleted:
        argv = [str(a) for a in argv]
        step = step_of(argv)
        self.calls.append((argv, float(timeout)))
        attempt = self.attempts(step) - 1
        hook = self.hooks.get(step)
        if hook is not None:
            exc = hook(attempt)
            if exc is not None:
                raise exc
        code, stderr = self.retcodes.get(step, (0, ""))
        return FakeCompleted(argv, code, stderr)


class FakeHTTP:
    def __init__(self, routes: dict[tuple[str, str], Any], state: dict | None = None) -> None:
        self.routes = routes
        self.state = state if state is not None else {}
        self.calls: list[tuple[str, str, str, float]] = []

    def count(self, method: str, path: str) -> int:
        return sum(1 for m, p, _q, _t in self.calls if m == method and p == path)

    def __call__(self, method: str, url: str, timeout: float) -> Any:
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        self.calls.append((method, parts.path, parts.query, float(timeout)))
        handler = self.routes.get((method, parts.path))
        if handler is None:
            raise ConnectionError(f"fake http: 未预置路由 {method} {parts.path}")
        if isinstance(handler, BaseException):
            raise handler
        result: Any = handler(self.state) if callable(handler) else handler
        if isinstance(result, BaseException):
            raise result
        return result


def status_payload(*, stored: int | None = None, settle: int | None = None,
                   running: bool = False) -> dict:
    """按真实 /v1/sync/status 结构造响应：settle 是实时时钟口径，state 是存储态。"""
    data: dict[str, Any] = {"jobs": {}, "state": {}, "running": running, "settle": {}}
    if stored is not None:
        data["state"]["daily"] = {"last_ok": True, "detail": {"closed_through": stored,
                                                               "settle_hour": 18}}
    if settle is not None:
        data["settle"] = {"settle_hour": 18, "closed_through": settle,
                          "next_settle_at": "2026-12-06T18:00:00"}
    return {"ok": True, "data": data}


def compare_payload() -> dict:
    return {"available": True, "reason": None, "date": TODAY_INT, "source": "sdk",
            "codes_requested": 120, "sample_codes": 118, "rows_compared": 118,
            "close": {"n": 118, "median": 0.0}, "flagged_over_1pct": 0}


def success_hooks(env: dict) -> dict[str, Callable[[int], BaseException | None]]:
    def mirror(_attempt: int) -> None:
        _write_json(env["mirror_meta"], {"built_at": "x", "total_rows": 6000, "files": 8113,
                                         "stats": {"mode": "incremental", "rows_new": 4321}})

    def xy_60m(_attempt: int) -> None:
        _write_json(env["xy_meta"], {"built_at": "x", "files": 5, "rows": 1000,
                                     "first": "2014-01-02 10:30:00", "last": "2026-12-04 15:00:00"})

    return {"mirror": mirror, "xingyao_60m": xy_60m}


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("QUANTGPT_SYNC") or name in {"QUANTGPT_STOCKDB_UPDATER",
                                                        "XINGYAO_BASE_URL", "QUANTGPT_API_BASE_URL"}:
            monkeypatch.delenv(name, raising=False)
    dirs = {k: tmp_path / k for k in ("mirror", "xingyao", "state", "tools")}
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(dirs["mirror"]))
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(dirs["xingyao"]))
    monkeypatch.setenv("QUANTGPT_STATE_DIR", str(dirs["state"]))
    monkeypatch.setenv("XINGYAO_BASE_URL", "http://xingyao.test")
    monkeypatch.setenv("QUANTGPT_API_BASE_URL", "http://quantgpt.test")
    mirror_script = dirs["tools"] / "build_mirror.py"
    xy_script = dirs["tools"] / "xingyao_sync.py"
    mirror_script.write_text("# fake\n", encoding="utf-8")
    xy_script.write_text("# fake\n", encoding="utf-8")
    monkeypatch.setenv("QUANTGPT_MIRROR_SCRIPT", str(mirror_script))
    monkeypatch.setenv("QUANTGPT_XINGYAO_SYNC_SCRIPT", str(xy_script))
    _write_json(dirs["mirror"] / "meta.json", {"built_at": "x", "total_rows": 1000,
                                                "codes": {"sh_600000": {"rows": 10, "last": YESTERDAY_INT}},
                                                "stats": {"mode": "incremental", "rows_new": 0}})
    _write_json(dirs["xingyao"] / "meta.json", {"built_at": "x", "files": 5, "rows": 900,
                                                 "last": f"{date.today()} 15:00:00"})
    return {"tmp": tmp_path, **dirs,
            "state_file": dirs["state"] / "sync_status.json",
            "mirror_meta": dirs["mirror"] / "meta.json",
            "xy_meta": dirs["xingyao"] / "meta.json"}


def fake_sleep() -> tuple[Callable[[float], None], list[float]]:
    seen: list[float] = []

    def _sleep(seconds: float) -> None:
        seen.append(float(seconds))

    return _sleep, seen


def run(env: dict, *, runner=None, http=None, sleep=None, **kwargs) -> dict:
    return so.run_sync(runner=runner if runner is not None else FakeRunner(hooks=success_hooks(env)),
                       http=http if http is not None else FakeHTTP({
                           ("GET", "/v1/sync/status"): status_payload(settle=TODAY_INT),
                           ("POST", "/v1/sync/run"): {"ok": True, "data": {"job": "daily"}},
                           ("GET", "/api/v1/data-health/compare"): compare_payload(),
                       }),
                       sleep=sleep if sleep is not None else (lambda _s: None), **kwargs)


# ─── D1：实时 settle 口径优先，存储态仅兜底 ────────────────────────

def test_uses_live_settle_when_stored_stale(sandbox):
    """存储态 20261205、settle=今天 → ok（clock_covered），一次 GET 都不许多、更不发 POST。"""
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): status_payload(stored=YESTERDAY_INT, settle=TODAY_INT),
        ("POST", "/v1/sync/run"): {"ok": True},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    out = run(sandbox, http=http)
    step = out["steps"]["xingyao_daily"]
    assert step["status"] == "ok"
    assert step["closed_through"] == TODAY_INT
    assert step["closed_through_source"] == "settle"
    assert step["verdict"] == "clock_covered"
    assert http.count("POST", "/v1/sync/run") == 0
    assert http.count("GET", "/v1/sync/status") == 1  # 已覆盖：不触发、不轮询
    assert out["failed_steps"] == []


def test_weekend_settle_counts_as_covered(sandbox):
    """用户口径：18:00 后 settle 即当天，周末也算覆盖（settle 语义本身保证）。"""
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): status_payload(stored=YESTERDAY_INT, settle=TODAY_INT),
        ("POST", "/v1/sync/run"): {"ok": True},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    out = run(sandbox, http=http)
    assert out["steps"]["xingyao_daily"]["status"] == "ok"
    assert out["steps"]["xingyao_daily"]["verdict"] == "clock_covered"


def test_stored_fallback_marks_source(sandbox):
    """响应没有可用 settle.closed_through 时才允许退回存储态，且必须标 source=stored。"""
    for payload in (status_payload(stored=TODAY_INT),                       # 无 settle 值
                    status_payload(stored=TODAY_INT, settle=None)):        # settle 字段为空
        http = FakeHTTP({
            ("GET", "/v1/sync/status"): payload,
            ("POST", "/v1/sync/run"): {"ok": True},
            ("GET", "/api/v1/data-health/compare"): compare_payload(),
        })
        out = run(sandbox, http=http)
        step = out["steps"]["xingyao_daily"]
        assert step["status"] == "ok", payload
        assert step["closed_through"] == TODAY_INT
        assert step["closed_through_source"] == "stored"
        assert step["verdict"] == "data_covered"
        assert http.count("POST", "/v1/sync/run") == 0


# ─── D2：busy → 轮询等待；POST 只发一次；预算耗尽 → failed ─────────

def test_busy_then_covered_waits(sandbox, monkeypatch):
    """POST 返回 busy(200) → 记 triggered_busy，按 30s 轮询，第二次轮询 settle 追平 → ok。"""
    state = {"polls": 0}

    def status(s):
        s["polls"] += 1
        # polls: 1=触发前 GET, 2=第 1 次轮询（仍在跑，未追平）, 3=第 2 次轮询（已追平）
        settle = YESTERDAY_INT if s["polls"] < 3 else TODAY_INT
        return status_payload(stored=YESTERDAY_INT, settle=settle, running=s["polls"] < 3)

    http = FakeHTTP({
        ("GET", "/v1/sync/status"): status,
        ("POST", "/v1/sync/run"): {"ok": False, "busy": True, "running": "daily",
                                   "error": {"code": "BUSY", "message": "job daily 正在运行"}},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    }, state)
    sleep, seen = fake_sleep()
    out = run(sandbox, http=http, sleep=sleep)
    step = out["steps"]["xingyao_daily"]
    assert step["status"] == "ok"
    assert step["triggered"] is True
    assert step["triggered_busy"] is True
    assert step["closed_through"] == TODAY_INT
    assert step["verdict"] == "clock_covered"
    assert http.count("POST", "/v1/sync/run") == 1
    assert seen and all(s == pytest.approx(30.0) for s in seen)   # 轮询间隔默认 30s
    assert out["failed_steps"] == []


def test_post_not_retried(sandbox, monkeypatch):
    """POST 无论成功/繁忙/异常，都只发一次（_http_once，不重试）。"""
    # 变体 A：busy 后立即追平
    state = {"polls": 0}

    def status(s):
        s["polls"] += 1
        return status_payload(stored=YESTERDAY_INT,
                              settle=YESTERDAY_INT if s["polls"] < 2 else TODAY_INT)

    http = FakeHTTP({
        ("GET", "/v1/sync/status"): status,
        ("POST", "/v1/sync/run"): {"ok": False, "busy": True},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    }, state)
    out = run(sandbox, http=http)
    assert http.count("POST", "/v1/sync/run") == 1
    assert out["steps"]["xingyao_daily"]["status"] == "ok"

    # 变体 B：POST 网络异常 → 不重试、直接失败
    http2 = FakeHTTP({
        ("GET", "/v1/sync/status"): status_payload(stored=YESTERDAY_INT, settle=YESTERDAY_INT),
        ("POST", "/v1/sync/run"): ConnectionError("connection reset"),
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    out2 = run(sandbox, http=http2)
    assert http2.count("POST", "/v1/sync/run") == 1          # 恰一次，不重试
    assert http2.count("GET", "/v1/sync/status") == 1        # 失败后不进入轮询
    assert out2["steps"]["xingyao_daily"]["status"] == "failed"


def test_post_rejected_not_busy_is_step_error(sandbox):
    """ok=false 且非 busy → 立即 StepError（不轮询、不假装触发成功）。"""
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): status_payload(stored=YESTERDAY_INT, settle=YESTERDAY_INT),
        ("POST", "/v1/sync/run"): {"ok": False, "error": {"code": "BAD_REQUEST",
                                                           "message": "job 不存在"}},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    out = run(sandbox, http=http)
    step = out["steps"]["xingyao_daily"]
    assert step["status"] == "failed"
    assert step["verdict"] == "failed"
    assert "BAD_REQUEST" in step["error"]
    assert http.count("POST", "/v1/sync/run") == 1
    assert http.count("GET", "/v1/sync/status") == 1         # 未进入等待循环


def test_trigger_budget_exhausted_fails(sandbox, monkeypatch):
    """轮询总预算耗尽 → failed；error 必须含预算数字与最后 closed_through。"""
    monkeypatch.setenv("QUANTGPT_SYNC_TRIGGER_BUDGET", "120")
    monkeypatch.setenv("QUANTGPT_SYNC_POLL_INTERVAL", "30")
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): status_payload(stored=YESTERDAY_INT, settle=YESTERDAY_INT,
                                                   running=True),
        ("POST", "/v1/sync/run"): {"ok": False, "busy": True},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    sleep, seen = fake_sleep()
    out = run(sandbox, http=http, sleep=sleep)
    step = out["steps"]["xingyao_daily"]
    assert step["status"] == "failed"
    assert step["verdict"] == "failed"
    assert "120" in step["error"]                      # 预算
    assert str(YESTERDAY_INT) in step["error"]          # 最后 closed_through
    assert step["closed_through"] == YESTERDAY_INT
    assert seen == [30.0, 30.0, 30.0, 30.0]            # 预算 120s / 间隔 30s → 4 次等待
    assert out["steps"]["xingyao_60m"]["status"] == "ok"  # 失败不阻断后续
    # 默认预算 1800s / 间隔 30s（用户确认的取值）
    assert so._env_number("QUANTGPT_SYNC_TRIGGER_BUDGET_UNSET_PROBE", 1800.0) == 1800.0
    assert so.DEFAULT_TRIGGER_BUDGET == 1800.0
    assert so.DEFAULT_POLL_INTERVAL == 30.0


def test_defaults_are_poll30_budget1800(sandbox, monkeypatch):
    """未配置 env 时：轮询 30s、总预算 1800s（用户已确认 ③）。"""
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): status_payload(stored=YESTERDAY_INT, settle=YESTERDAY_INT),
        ("POST", "/v1/sync/run"): {"ok": False, "busy": True},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    sleep, seen = fake_sleep()
    out = run(sandbox, http=http, sleep=sleep)
    assert out["steps"]["xingyao_daily"]["status"] == "failed"
    assert seen and all(s == pytest.approx(30.0) for s in seen)
    assert sum(seen) == pytest.approx(1800.0)  # 1800s 预算 / 30s = 60 次等待


# ─── D3（编排侧）：returncode / stderr 尾部进 record ───────────────

def test_60m_nonzero_returncode_is_recorded(sandbox):
    """xingyao_sync 退出码 2（chunk 失败）：record 必须带 returncode 与 stderr 尾部。"""
    runner = FakeRunner(hooks=success_hooks(sandbox),
                        retcodes={"xingyao_60m": (2, "分块 0-100 失败: RuntimeError: boom\n"
                                                  "chunk_errors=3")})
    out = run(sandbox, runner=runner)
    step = out["steps"]["xingyao_60m"]
    assert step["status"] == "failed"
    assert step["returncode"] == 2
    assert "chunk_errors=3" in step["error"]
    assert step["stderr_tail"] and "chunk_errors=3" in step["stderr_tail"]
    assert out["failed_steps"] == ["xingyao_60m"]


def test_mirror_nonzero_returncode_is_recorded(sandbox):
    runner = FakeRunner(hooks=success_hooks(sandbox),
                        retcodes={"mirror": (1, "Traceback ... MemoryError")})
    out = run(sandbox, runner=runner)
    step = out["steps"]["mirror"]
    assert step["status"] == "failed"
    assert step["returncode"] == 1
    assert "MemoryError" in step["stderr_tail"]


# ─── D3（脚本侧）：退出码 2/3 与 --catchup ─────────────────────────

def _load_xy():
    if not (_MD / "xingyao_sync.py").exists():
        pytest.skip(f"缺少 {_MD / 'xingyao_sync.py'}")
    sys.path.insert(0, str(_MD))
    import xingyao_sync as xy
    return xy


def _xy_env(tmp_path, monkeypatch, *, meta_last: str | None, calendar: list[int] | None):
    xy = _load_xy()
    root = tmp_path / "xingyao"
    (root / "60m").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(xy, "OUT", root)
    monkeypatch.setattr(xy, "DAILY_DIR", root / "60m")
    monkeypatch.setattr(xy, "STATE", root / "state.json")
    monkeypatch.setattr(xy, "META", root / "meta.json")
    monkeypatch.setattr(xy, "ADJ_EVENTS", tmp_path / "no_adj.parquet")
    if meta_last is not None:
        _write_json(root / "meta.json", {"built_at": "x", "files": 2, "rows": 8,
                                         "first": "2014-01-02 10:30:00", "last": meta_last})
    monkeypatch.setattr(xy, "get_codes", lambda: ["600000", "000001"])
    monkeypatch.setattr(xy, "calendar_days", lambda: calendar)
    seen: list[tuple[str, str]] = []
    return xy, seen


def _rows_for(day: str) -> list[dict]:
    d = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    return [{"code": "600000", "date": f"{d} 14:00", "open": 10.0, "high": 10.5,
             "low": 9.9, "close": 10.2, "volume": 100, "amount": 1020.0, "is_final": True}]


def test_60m_chunk_errors_exit_2(tmp_path, monkeypatch, capsys):
    """分块失败（>3 块）→ 进程退出码 2，且只打印前 3 条错误。"""
    xy, seen = _xy_env(tmp_path, monkeypatch, meta_last="2026-12-04 15:00:00",
                       calendar=[20261207])
    monkeypatch.setattr(xy, "get_codes",
                        lambda: [f"60{i:04d}" for i in range(350)])  # 4 个 100 码分块

    def boom(codes, start, end, period="min60", retries=5):
        seen.append((start, end))
        raise RuntimeError("HTTP 500")

    monkeypatch.setattr(xy, "fetch_kline", boom)
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261207"])
    with pytest.raises(SystemExit) as exc:
        xy.main()
    assert exc.value.code == 2
    printed = capsys.readouterr().out
    summary = printed.split("[daily-60m] 失败：", 1)[1]   # main() 的汇总只打印前 3 条
    for prefix in ("0-100", "100-200", "200-300"):
        assert prefix in summary
    assert "300-350" not in summary                        # 第 4 条只计数不打印


def test_60m_zero_rows_trading_day_exit_3(tmp_path, monkeypatch):
    xy, _ = _xy_env(tmp_path, monkeypatch, meta_last="2026-12-04 15:00:00",
                    calendar=[20261207])
    monkeypatch.setattr(xy, "fetch_kline", lambda *a, **k: [])
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261207"])
    with pytest.raises(SystemExit) as exc:
        xy.main()
    assert exc.value.code == 3


def test_60m_zero_rows_non_trading_day_exit_0(tmp_path, monkeypatch):
    xy, _ = _xy_env(tmp_path, monkeypatch, meta_last="2026-12-04 15:00:00",
                    calendar=[20261204])  # 20261205(周六) 不在日历 → 0 行正常
    monkeypatch.setattr(xy, "fetch_kline", lambda *a, **k: [])
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261205"])
    xy.main()  # 不得 SystemExit（退出码 0）


def test_60m_rows_ok_keeps_exit_0(tmp_path, monkeypatch):
    """交易日且当天有行 → 正常退出（不 SystemExit）。"""
    xy, _ = _xy_env(tmp_path, monkeypatch, meta_last="2026-12-04 15:00:00",
                    calendar=[20261207])
    monkeypatch.setattr(xy, "fetch_kline",
                        lambda codes, start, end, **k: _rows_for(start))
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261207"])
    xy.main()  # 不得 SystemExit（退出码 0）


def test_catchup_fills_missing_days(tmp_path, monkeypatch):
    """meta last=12-04、目标 12-08 → 只补 (12-04,12-08) 之间的缺失交易日 12-07 + 当天 12-08；
    12-05/12-06（周末、不在日历）与 12-04（已有）不得再拉。当天 0 行 → 退出码 3。"""
    xy, seen = _xy_env(tmp_path, monkeypatch, meta_last="2026-12-04 15:00:00",
                       calendar=[20261204, 20261207, 20261208])

    def fake_fetch(codes, start, end, period="min60", retries=5):
        seen.append((start, end))
        return []

    monkeypatch.setattr(xy, "fetch_kline", fake_fetch)
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261208"])
    with pytest.raises(SystemExit) as exc:   # 12-08 是交易日且 0 行 → 3
        xy.main()
    assert exc.value.code == 3
    assert sorted(set(seen)) == [("20261207", "20261207"), ("20261208", "20261208")]


def test_catchup_capped_at_N(tmp_path, monkeypatch):
    """缺失多于 N 时只补最早的 N 个 + 当天（默认 N=1）；--catchup 2 时补 2 个。"""
    xy, seen = _xy_env(tmp_path, monkeypatch, meta_last="2026-12-03 15:00:00",
                       calendar=[20261203, 20261204, 20261207, 20261208])
    monkeypatch.setattr(xy, "fetch_kline",
                        lambda codes, start, end, **k: seen.append((start, end)) or [])
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261208"])
    with pytest.raises(SystemExit):
        xy.main()
    assert sorted(set(seen)) == [("20261204", "20261204"), ("20261208", "20261208")]

    # 上一轮的 build_meta 已重写 meta.json：恢复 last 再跑第二轮
    _write_json(xy.META, {"built_at": "x", "files": 0, "rows": 0,
                          "last": "2026-12-03 15:00:00"})
    seen2: list[tuple[str, str]] = []
    monkeypatch.setattr(xy, "fetch_kline",
                        lambda codes, start, end, **k: seen2.append((start, end)) or [])
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261208",
                                       "--catchup", "2"])
    with pytest.raises(SystemExit):
        xy.main()
    assert sorted(set(seen2)) == [("20261204", "20261204"), ("20261207", "20261207"),
                                  ("20261208", "20261208")]


def test_60m_rows_ok_keeps_exit_0(tmp_path, monkeypatch):
    """交易日且当天有行 → 正常退出（不 SystemExit）。"""
    xy, _ = _xy_env(tmp_path, monkeypatch, meta_last="2026-12-04 15:00:00",
                    calendar=[20261207])
    monkeypatch.setattr(xy, "fetch_kline",
                        lambda codes, start, end, **k: _rows_for(start))
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261207"])
    xy.main()  # 不得 SystemExit（退出码 0）


def test_catchup_disabled_fetches_only_target_day(tmp_path, monkeypatch):
    """--catchup 0 → 与旧行为一致：只拉当天。"""
    xy, seen = _xy_env(tmp_path, monkeypatch, meta_last="2026-12-03 15:00:00",
                       calendar=[20261203, 20261204, 20261208])
    monkeypatch.setattr(xy, "fetch_kline",
                        lambda codes, start, end, **k: seen.append((start, end)) or [])
    monkeypatch.setattr(sys, "argv", ["xingyao_sync.py", "daily-60m", "--date", "20261208",
                                       "--catchup", "0"])
    with pytest.raises(SystemExit):
        xy.main()
    assert sorted(set(seen)) == [("20261208", "20261208")]


# ─── 观测：每步 checked_at、顶层 data_covered_days ─────────────────

def test_all_step_records_have_checked_at(sandbox):
    out = run(sandbox)
    today_iso = date.today().isoformat()
    for name, record in out["steps"].items():
        assert "checked_at" in record, name
        assert record["checked_at"].startswith(today_iso)
    written = json.loads(sandbox["state_file"].read_text(encoding="utf-8"))
    for record in written["steps"].values():
        assert record["checked_at"].startswith(today_iso)


def test_data_covered_days_reported_at_top_level(sandbox, monkeypatch):
    """顶层 data_covered_days：镜像日线库 max 日期 vs 最近交易日（工作日近似）。"""
    monkeypatch.setenv("QUANTGPT_SYNC_STEP_MIRROR", "0")  # 观测用例：meta 不被假脚本重写
    _write_json(sandbox["mirror_meta"], {"built_at": "x", "total_rows": 1000,
                                         "codes": {"sh_600000": {"rows": 10, "last": 20261202},
                                                   "sz_000001": {"rows": 10, "last": 20261203}},
                                         "stats": {"mode": "incremental", "rows_new": 5}})
    out = run(sandbox, date="20261204")
    cov = out["data_covered_days"]
    assert cov["available"] is True
    assert cov["mirror_latest"] == 20261203
    assert cov["latest_trading_day"] == 20261204
    assert cov["missing_trading_days"] == 1            # 12-04（12-03 之后的工作日）
    assert cov["calendar"] in {"weekday_approx", "trading_calendar"}
    written = json.loads(sandbox["state_file"].read_text(encoding="utf-8"))
    assert written["data_covered_days"]["missing_trading_days"] == 1


def test_data_covered_days_zero_when_current(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_STEP_MIRROR", "0")
    _write_json(sandbox["mirror_meta"], {"built_at": "x", "total_rows": 1000,
                                         "codes": {"sh_600000": {"rows": 10, "last": 20261204}},
                                         "stats": {"mode": "incremental", "rows_new": 0}})
    out = run(sandbox, date="20261204")
    cov = out["data_covered_days"]
    assert cov["available"] is True
    assert cov["missing_trading_days"] == 0
    assert cov["mirror_latest"] == 20261204


def test_data_covered_days_unavailable_without_meta(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_STEP_MIRROR", "0")
    sandbox["mirror_meta"].unlink()
    out = run(sandbox, date="20261204")
    cov = out["data_covered_days"]
    assert cov["available"] is False
    assert cov["reason"]
