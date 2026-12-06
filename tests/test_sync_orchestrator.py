"""18:00 三源同步编排单测（T7）。

纪律：全部 mock —— 注入假 runner（顶替 subprocess.run）/ 假 http（顶替 HTTP 客户端）/
假 sleep（顶替退避等待），目录用 tmp_path 造 mirror·xingyao·state：
**不联网、不跑真实脚本、不碰真实数据根**。
真实干跑只在文件末尾，标 integration + skipif（QUANTGPT_SYNC_INTEGRATION=1 才跑）。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from quantgpt import api_server
from quantgpt import scheduler_registry
from quantgpt import sync_orchestrator as so
from quantgpt.routes import data_health as dh

_INTEGRATION = os.environ.get("QUANTGPT_SYNC_INTEGRATION") == "1"

TODAY_INT = int(date.today().strftime("%Y%m%d"))
TODAY_STR = date.today().strftime("%Y%m%d")
YESTERDAY_INT = int((date.today() - timedelta(days=1)).strftime("%Y%m%d"))

STEP_NAMES = {"stockdb_updater", "mirror", "xingyao_daily", "xingyao_60m", "reconcile_snapshot",
              "fundamentals_pit"}
#: T34 之前的行情五步（顺序与语义不得变；fundamentals_pit 只能排在它们之后）。
CORE_STEP_NAMES = STEP_NAMES - {"fundamentals_pit"}
RECORD_KEYS = {"status", "duration_seconds", "rows_new", "error", "reason", "attempts"}
TOP_KEYS = {"ran_at", "started_at", "date", "steps", "failed_steps", "ok", "duration_seconds"}


# ─── 假基础设施 ────────────────────────────────────────────────────

def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def step_of(argv: list[str]) -> str:
    joined = " ".join(argv)
    if "build_mirror" in joined:
        return "mirror"
    if "xingyao_sync" in joined:
        return "xingyao_60m"
    if "pit_maintenance" in joined:
        return "fundamentals_pit"
    if "updater" in joined or "数据更新" in joined:
        return "stockdb_updater"
    return "custom"


class FakeCompleted:
    def __init__(self, argv: list[str]) -> None:
        self.args = argv
        self.returncode = 0
        self.stdout = "ok"
        self.stderr = ""


class FakeRunner:
    """顶替 subprocess.run：hooks[step](attempt) 返回异常即该次尝试失败，返回 None 即成功。"""

    def __init__(self, hooks: dict[str, Callable[[int], BaseException | None]] | None = None,
                 timeout_steps: tuple[str, ...] = ()) -> None:
        self.hooks = hooks or {}
        self.timeout_steps = set(timeout_steps)
        self.calls: list[tuple[list[str], float]] = []
        self.cwd_calls: list[tuple[list[str], str | None]] = []

    def attempts(self, step: str) -> int:
        return sum(1 for argv, _ in self.calls if step_of(argv) == step)

    def argv_for(self, step: str) -> list[list[str]]:
        return [argv for argv, _ in self.calls if step_of(argv) == step]

    def cwd_for(self, step: str) -> list[str | None]:
        return [cwd for argv, cwd in self.cwd_calls if step_of(argv) == step]

    def timeouts_for(self, step: str) -> list[float]:
        return [t for argv, t in self.calls if step_of(argv) == step]

    def argv_containing(self, fragment: str) -> list[list[str]]:
        return [argv for argv, _ in self.calls if fragment in " ".join(argv)]

    def timeouts(self) -> list[float]:
        return [timeout for _, timeout in self.calls]

    def __call__(self, argv: Any, timeout: float, *, cwd: str | None = None) -> FakeCompleted:
        argv = [str(a) for a in argv]
        step = step_of(argv)
        self.calls.append((argv, float(timeout)))
        self.cwd_calls.append((argv, cwd))
        attempt = self.attempts(step) - 1
        if step in self.timeout_steps:
            raise subprocess.TimeoutExpired(cmd=" ".join(argv), timeout=timeout)
        hook = self.hooks.get(step)
        if hook is not None:
            exc = hook(attempt)
            if exc is not None:
                raise exc
        return FakeCompleted(argv)


class FakeHTTP:
    """顶替 HTTP：routes[(method, path)] → payload 或抛异常；query 单独记录。"""

    def __init__(self, routes: dict[tuple[str, str], Any], state: dict | None = None) -> None:
        self.routes = routes
        self.state = state if state is not None else {}
        self.calls: list[tuple[str, str, str, float]] = []

    def count(self, method: str, path: str) -> int:
        return sum(1 for m, p, _q, _t in self.calls if m == method and p == path)

    def paths(self) -> list[str]:
        return [p for _m, p, _q, _t in self.calls]

    def __call__(self, method: str, url: str, timeout: float) -> Any:
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        path = parts.path
        self.calls.append((method, path, parts.query, float(timeout)))
        handler = self.routes.get((method, path))
        if handler is None:
            raise ConnectionError(f"fake http: 未预置路由 {method} {path}")
        if isinstance(handler, BaseException):
            raise handler
        result: Any = handler(self.state) if callable(handler) else handler
        if isinstance(result, BaseException):
            raise result
        return result


def sync_status_payload(closed_through: int) -> dict:
    return {"ok": True, "data": {"state": {"daily": {
        "last_ok": True, "last_attempt": "2026-12-05T18:00:04",
        "detail": {"closed_through": closed_through, "settle_hour": 18, "upserted": 33456},
    }}}}


def compare_payload(*, available: bool = True) -> dict:
    if not available:
        return {"available": False, "reason": "无可对账样本：镜像命中 0 行", "error": None,
                "date": TODAY_INT, "sample_codes": 0, "rows_compared": 0,
                "close": {"n": 0, "median": None}, "flagged_over_1pct": 0}
    return {"available": True, "reason": None, "date": TODAY_INT, "source": "sdk",
            "codes_requested": 120, "codes_returned": 119, "sample_codes": 118, "rows_compared": 118,
            "close": {"n": 118, "median": 0.0, "p95": 0.0002, "max": 0.0011},
            "volume": {"n": 118, "median": 1e-6, "p95": 3e-6, "max": 9e-6},
            "amount": {"n": 118, "median": 0.0, "p95": 0.004, "max": 0.027},
            "worst": [{"code": "600000", "max_rel": 0.0011}],
            "flagged_over_1pct": 0, "cached": False}


def standard_http(*, closed_through: int = TODAY_INT, compare: dict | None = None) -> FakeHTTP:
    state = {"closed_through": closed_through}

    def daily_status(_state: dict) -> dict:
        return sync_status_payload(_state["closed_through"])

    def run_daily(state_now: dict) -> dict:
        state_now["closed_through"] = TODAY_INT
        return {"ok": True, "data": {"job": "daily", "started": True}}

    return FakeHTTP({
        ("GET", "/v1/sync/status"): daily_status,
        ("POST", "/v1/sync/run"): run_daily,
        ("GET", "/api/v1/data-health/compare"): compare if compare is not None else compare_payload(),
    }, state)


def success_hooks(env: dict) -> dict[str, Callable[[int], BaseException | None]]:
    """成功副作用：镜像/60m 的 meta.json 由‘被跑的脚本’（假 runner）写回。"""

    def mirror(_attempt: int) -> None:
        _write_json(env["mirror_meta"], {
            "built_at": "2026-12-05T18:01:02", "total_rows": 6000, "files": 8113,
            "stats": {"mode": "incremental", "codes_written": 8113, "rows_total": 6000, "rows_new": 4321},
        })

    def xy_60m(_attempt: int) -> None:
        _write_json(env["xy_meta"], {"built_at": "2026-12-05T18:03:11", "files": 5, "rows": 1000,
                                     "first": "2014-01-02 09:30:00", "last": f"{date.today()} 14:00:00"})

    return {"mirror": mirror, "xingyao_60m": xy_60m}


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """干净 env + tmp 数据根（mirror/xingyao/state 各带初始 meta）。"""
    for name in list(os.environ):
        if name.startswith("QUANTGPT_SYNC") or name == "QUANTGPT_STOCKDB_UPDATER":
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
    _write_json(dirs["mirror"] / "meta.json", {
        "built_at": "2026-12-05T09:21:38", "total_rows": 1000,
        "stats": {"mode": "incremental", "rows_total": 1000, "rows_new": 0}})
    _write_json(dirs["xingyao"] / "meta.json", {"built_at": "2026-12-05T13:52:38", "files": 5, "rows": 900})
    return {
        "tmp": tmp_path, **dirs,
        "state_file": dirs["state"] / "sync_status.json",
        "mirror_meta": dirs["mirror"] / "meta.json",
        "xy_meta": dirs["xingyao"] / "meta.json",
        "mirror_script": mirror_script, "xy_script": xy_script,
    }


def fake_sleep() -> tuple[Callable[[float], None], list[float]]:
    seen: list[float] = []

    def _sleep(seconds: float) -> None:
        seen.append(float(seconds))

    return _sleep, seen


def run(env: dict, *, runner=None, http=None, sleep=None, **kwargs) -> dict:
    return so.run_sync(runner=runner if runner is not None else FakeRunner(hooks=success_hooks(env)),
                       http=http if http is not None else standard_http(),
                       sleep=sleep if sleep is not None else (lambda _s: None), **kwargs)


# ─── 正常链路 ──────────────────────────────────────────────────────

def test_happy_path_full_chain(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_STOCKDB_UPDATER", "G:/ptrade/free-stockdb/stockdb/数据更新.exe -run")
    runner = FakeRunner(hooks=success_hooks(sandbox))
    http = standard_http()
    out = run(sandbox, runner=runner, http=http)

    assert out["ok"] is True
    assert out["failed_steps"] == []
    assert out["date"] == TODAY_INT
    assert set(out["steps"]) == STEP_NAMES
    assert all(out["steps"][name]["status"] == "ok" for name in STEP_NAMES)
    assert out["steps"]["stockdb_updater"]["attempts"] == 1
    assert out["steps"]["mirror"]["rows_new"] == 4321
    assert out["steps"]["xingyao_60m"]["rows_new"] == 100
    assert out["steps"]["xingyao_daily"]["closed_through"] == TODAY_INT
    assert out["steps"]["reconcile_snapshot"]["summary"]["flagged_over_1pct"] == 0
    assert out["steps"]["reconcile_snapshot"]["summary"]["rows_compared"] == 118

    # 步骤顺序 + 默认超时（子进程 1800s，HTTP 60s）
    assert runner.argv_for("stockdb_updater") == [["G:/ptrade/free-stockdb/stockdb/数据更新.exe", "-run"]]
    assert runner.argv_for("mirror") == [[sys.executable, str(sandbox["mirror_script"]), "--incremental"]]
    assert runner.argv_for("xingyao_60m") == [[sys.executable, str(sandbox["xy_script"]),
                                               "daily-60m", "--date", TODAY_STR]]
    assert all(timeout == 1800.0 for argv, timeout in runner.calls
               if step_of(argv) != "fundamentals_pit")      # PIT 步用自己的超时（见 T34 用例）
    assert [(m, p, q) for m, p, q, _t in http.calls] == [
        ("GET", "/v1/sync/status", ""),
        ("GET", "/api/v1/data-health/compare", "sample=120"),
    ]
    assert all(timeout == 60.0 for _m, _p, _q, timeout in http.calls)

    written = json.loads(sandbox["state_file"].read_text(encoding="utf-8"))
    assert written["steps"]["mirror"]["rows_new"] == 4321
    assert written["ok"] is True and written["failed_steps"] == []
    assert written["date"] == TODAY_INT
    assert written["ran_at"].startswith(date.today().isoformat())
    assert written["started_at"].startswith(date.today().isoformat())
    assert out["state_written"] is True and Path(out["state_path"]) == sandbox["state_file"]


def test_state_file_schema(sandbox):
    out = run(sandbox)
    written = json.loads(sandbox["state_file"].read_text(encoding="utf-8"))
    assert TOP_KEYS <= set(written)
    assert written["schedule"] == "18:00"
    assert isinstance(written["date"], int) and written["date"] == TODAY_INT
    assert set(written["steps"]) == STEP_NAMES
    for name, record in written["steps"].items():
        assert RECORD_KEYS <= set(record), name
        assert record["status"] in {"ok", "failed", "skipped"}
        assert isinstance(record["duration_seconds"], float)
        assert record["duration_seconds"] >= 0.0
        assert isinstance(record["attempts"], int)
        assert record["optional"] == (name == "fundamentals_pit")
        if record["status"] == "skipped" and name not in {"fundamentals_pit"}:
            assert record["attempts"] == 0          # 未执行的步骤不得伪装成尝试过
        elif record["status"] != "skipped":
            assert record["attempts"] >= 1
        assert isinstance(record["error"], str) or record["error"] is None
        assert isinstance(record["reason"], str) or record["reason"] is None
    # 与写盘完全一致（返回值不得比文件多写内容）
    assert {k: v for k, v in out.items() if k not in {"state_written", "state_path", "state_error"}} == written
    assert out["ok"] is True


def test_explicit_date_argument(sandbox):
    runner = FakeRunner(hooks=success_hooks(sandbox))
    out = run(sandbox, runner=runner, date="2026-12-04")
    assert out["date"] == 20261204
    assert runner.argv_for("xingyao_60m") == [[sys.executable, str(sandbox["xy_script"]),
                                               "daily-60m", "--date", "20261204"]]


def test_state_dir_is_created_when_missing(sandbox):
    import shutil

    shutil.rmtree(sandbox["state"])
    assert not sandbox["state"].exists()
    out = run(sandbox)
    assert out["state_written"] is True
    assert sandbox["state_file"].exists()


# ─── 失败隔离 / 重试 / 超时 ────────────────────────────────────────

def test_step_failure_does_not_block_later_steps(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_STOCKDB_UPDATER", "G:/ptrade/updater.exe -run")
    hooks = success_hooks(sandbox)
    hooks["mirror"] = lambda attempt: RuntimeError("build_mirror 崩了")
    runner = FakeRunner(hooks=hooks)
    http = standard_http()
    out = run(sandbox, runner=runner, http=http)

    assert out["steps"]["mirror"]["status"] == "failed"
    assert "build_mirror 崩了" in out["steps"]["mirror"]["error"]
    # 后续步骤照旧执行且成功
    assert runner.attempts("xingyao_60m") == 1
    assert http.count("GET", "/api/v1/data-health/compare") == 1
    assert out["steps"]["xingyao_60m"]["status"] == "ok"
    assert out["steps"]["xingyao_60m"]["rows_new"] == 100
    assert out["steps"]["reconcile_snapshot"]["status"] == "ok"
    assert out["failed_steps"] == ["mirror"]
    assert out["ok"] is False
    json.loads(sandbox["state_file"].read_text(encoding="utf-8"))  # 失败也必须落状态


def test_multiple_failures_all_recorded(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_STOCKDB_UPDATER", "G:/ptrade/updater.exe -run")
    hooks = success_hooks(sandbox)
    hooks["mirror"] = lambda attempt: RuntimeError("mirror boom")
    hooks["xingyao_60m"] = lambda attempt: RuntimeError("60m boom")
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): ConnectionError("星耀不可达"),
        ("POST", "/v1/sync/run"): ConnectionError("星耀不可达"),
        ("GET", "/api/v1/data-health/compare"): ConnectionError("服务不可用"),
    })
    out = run(sandbox, runner=FakeRunner(hooks=hooks), http=http)
    assert out["failed_steps"] == ["mirror", "xingyao_daily", "xingyao_60m", "reconcile_snapshot"]
    assert out["steps"]["stockdb_updater"]["status"] == "ok"
    assert out["ok"] is False
    assert out["steps"]["xingyao_daily"]["error"] and out["steps"]["reconcile_snapshot"]["error"]


def test_retry_three_attempts_with_backoff(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_BACKOFF", "2")
    sleep, seen = fake_sleep()
    runner = FakeRunner(hooks=dict(success_hooks(sandbox),
                                  mirror=lambda attempt: RuntimeError("boom")))
    out = run(sandbox, runner=runner, sleep=sleep)
    assert runner.attempts("mirror") == 3
    assert seen == [2.0, 4.0]                      # 退避只在失败之间，最后一次不 sleep
    assert out["steps"]["mirror"]["status"] == "failed"
    assert out["steps"]["mirror"]["attempts"] == 3
    assert "boom" in out["steps"]["mirror"]["error"]
    assert out["steps"]["mirror"]["reason"]


def test_success_after_retries(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_BACKOFF", "1")
    hooks = success_hooks(sandbox)
    succeed = hooks["xingyao_60m"]
    hooks["xingyao_60m"] = lambda attempt: RuntimeError("UPSTREAM_BUSY") if attempt < 2 else succeed(attempt)
    sleep, seen = fake_sleep()
    out = run(sandbox, runner=FakeRunner(hooks=hooks), sleep=sleep)
    assert out["steps"]["xingyao_60m"]["status"] == "ok"
    assert out["steps"]["xingyao_60m"]["attempts"] == 3
    assert out["steps"]["xingyao_60m"]["rows_new"] == 100
    assert seen == [1.0, 2.0]                      # 指数退避：base * 2^(n-1)
    assert out["failed_steps"] == [] and out["ok"] is True


def test_http_failure_retries_three_times(sandbox):
    boom = ConnectionError("connection refused")
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): boom,
        ("POST", "/v1/sync/run"): boom,
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    out = run(sandbox, http=http)
    assert http.count("GET", "/v1/sync/status") == 3
    assert http.count("POST", "/v1/sync/run") == 0     # 请求都失败，不该触发 daily 任务
    assert out["steps"]["xingyao_daily"]["status"] == "failed"
    assert "connection refused" in out["steps"]["xingyao_daily"]["error"]
    assert out["steps"]["xingyao_daily"]["reason"]
    assert out["steps"]["reconcile_snapshot"]["status"] == "ok"   # 隔离：不受上一步失败影响


def test_subprocess_timeout_is_caught_and_retried(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_TIMEOUT", "7")
    runner = FakeRunner(hooks=dict(success_hooks(sandbox)), timeout_steps=("mirror",))
    out = run(sandbox, runner=runner)
    assert all(timeout == 7.0 for argv, timeout in runner.calls if step_of(argv) != "fundamentals_pit")
    assert runner.attempts("mirror") == 3
    assert out["steps"]["mirror"]["status"] == "failed"
    assert "timeout" in out["steps"]["mirror"]["error"].lower()
    assert "7" in out["steps"]["mirror"]["error"]
    assert out["steps"]["xingyao_60m"]["status"] == "ok"
    assert out["failed_steps"] == ["mirror"]


def test_http_timeout_setting_applied(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_HTTP_TIMEOUT", "1.5")
    http = standard_http()
    out = run(sandbox, http=http)
    assert all(timeout == 1.5 for _m, _p, _q, timeout in http.calls)
    assert out["ok"] is True


# ─── 星耀 daily 状态校验 ───────────────────────────────────────────

def test_xingyao_daily_triggers_run_once_when_stale(sandbox):
    http = standard_http(closed_through=YESTERDAY_INT)
    out = run(sandbox, http=http)
    assert http.count("POST", "/v1/sync/run") == 1
    assert http.count("GET", "/v1/sync/status") == 2      # 触发后复查一次
    step = out["steps"]["xingyao_daily"]
    assert step["status"] == "ok" and step["triggered"] is True
    assert step["closed_through"] == TODAY_INT
    assert out["failed_steps"] == []


def test_xingyao_daily_still_stale_after_single_trigger(sandbox):
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): sync_status_payload(YESTERDAY_INT),
        ("POST", "/v1/sync/run"): {"ok": True, "data": {"job": "daily", "started": True}},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    out = run(sandbox, http=http)
    assert http.count("POST", "/v1/sync/run") == 1        # 只允许触发一次
    step = out["steps"]["xingyao_daily"]
    assert step["status"] == "failed"
    assert str(YESTERDAY_INT) in step["reason"]
    assert step["closed_through"] == YESTERDAY_INT
    assert out["failed_steps"] == ["xingyao_daily"]
    assert out["steps"]["xingyao_60m"]["status"] == "ok"  # 失败不阻断后续


def test_xingyao_daily_accepts_newer_closed_through(sandbox):
    http = standard_http(closed_through=29991231)
    out = run(sandbox, http=http)
    assert out["steps"]["xingyao_daily"]["status"] == "ok"
    assert http.count("POST", "/v1/sync/run") == 0


def test_xingyao_daily_missing_field_is_failed(sandbox):
    http = FakeHTTP({
        ("GET", "/v1/sync/status"): {"ok": True, "data": {"state": {}}},
        ("POST", "/v1/sync/run"): {"ok": True},
        ("GET", "/api/v1/data-health/compare"): compare_payload(),
    })
    out = run(sandbox, http=http)
    step = out["steps"]["xingyao_daily"]
    assert step["status"] == "failed"
    assert "closed_through" in step["error"]


def test_xingyao_daily_base_url_unset_skips_step(sandbox, monkeypatch):
    monkeypatch.setenv("XINGYAO_BASE_URL", "")
    out = run(sandbox)
    assert out["steps"]["xingyao_daily"]["status"] == "skipped"
    assert out["steps"]["xingyao_daily"]["reason"]


# ─── 对账快照 ──────────────────────────────────────────────────────

def test_reconcile_snapshot_records_summary(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_SAMPLE", "80")
    out = run(sandbox, http=standard_http())
    step = out["steps"]["reconcile_snapshot"]
    assert step["status"] == "ok"
    assert step["summary"]["date"] == TODAY_INT
    assert step["summary"]["rows_compared"] == 118
    assert step["summary"]["close"]["p95"] == 0.0002
    assert step["summary"]["flagged_over_1pct"] == 0
    assert out["steps"]["mirror"]["rows_new"] == 4321


def test_reconcine_unavailable_marks_failed_but_isolated(sandbox):
    http = standard_http(compare=compare_payload(available=False))
    out = run(sandbox, http=http)
    step = out["steps"]["reconcile_snapshot"]
    assert step["status"] == "failed"
    assert "无可对账样本" in step["reason"]
    assert out["failed_steps"] == ["reconcile_snapshot"]
    assert out["steps"]["mirror"]["status"] == "ok"
    assert out["steps"]["xingyao_60m"]["status"] == "ok"


# ─── env 开关 / 命令覆盖 ───────────────────────────────────────────

def test_stockdb_updater_skipped_when_unconfigured(sandbox):
    out = run(sandbox)
    assert out["steps"]["stockdb_updater"]["status"] == "skipped"
    assert "QUANTGPT_STOCKDB_UPDATER" in out["steps"]["stockdb_updater"]["reason"]
    assert out["steps"]["stockdb_updater"]["attempts"] == 0
    assert out["failed_steps"] == [] and out["ok"] is True


@pytest.mark.parametrize("flag", ["0", "false", "off"])
def test_each_step_can_be_disabled_by_env(sandbox, monkeypatch, flag):
    monkeypatch.setenv("QUANTGPT_SYNC_STEP_XINGYAO_60M", flag)
    runner = FakeRunner(hooks=success_hooks(sandbox))
    out = run(sandbox, runner=runner)
    assert out["steps"]["xingyao_60m"]["status"] == "skipped"
    assert out["steps"]["xingyao_60m"]["reason"]
    assert runner.attempts("xingyao_60m") == 0
    assert out["steps"]["mirror"]["status"] == "ok"
    assert out["steps"]["reconcile_snapshot"]["status"] == "ok"
    assert out["failed_steps"] == [] and out["ok"] is True


def test_disabled_step_never_in_command_override(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_STEP_MIRROR", "0")
    monkeypatch.setenv("QUANTGPT_SYNC_CMD_MIRROR", "python custom.py")
    runner = FakeRunner()
    out = run(sandbox, runner=runner)
    assert out["steps"]["mirror"]["status"] == "skipped"
    assert runner.argv_for("mirror") == []


def test_command_override_is_used_verbatim(sandbox, monkeypatch):
    override = f'"{sandbox["tmp"] / "custom build.py"}" --full --kinds stock'
    monkeypatch.setenv("QUANTGPT_SYNC_CMD_MIRROR", override)
    runner = FakeRunner()
    out = run(sandbox, runner=runner)
    argv = runner.argv_containing("custom build.py")
    assert argv == [[str(sandbox["tmp"] / "custom build.py"), "--full", "--kinds", "stock"]]
    assert out["steps"]["mirror"]["status"] == "ok"
    assert out["steps"]["mirror"]["reason"] == "镜像增量构建完成"
    assert out["steps"]["mirror"]["rows_new"] == 0


def test_updater_command_keeps_windows_backslashes(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_STOCKDB_UPDATER", r"G:\ptrade\free-stockdb\stockdb\数据更新.exe -run")
    runner = FakeRunner(hooks=success_hooks(sandbox))
    out = run(sandbox, runner=runner)
    assert runner.argv_for("stockdb_updater") == [[r"G:\ptrade\free-stockdb\stockdb\数据更新.exe", "-run"]]
    assert out["steps"]["stockdb_updater"]["status"] == "ok"


def test_missing_builtin_script_is_skipped_not_retried(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_MIRROR_SCRIPT", str(sandbox["tools"] / "nope.py"))
    runner = FakeRunner(hooks=success_hooks(sandbox))
    out = run(sandbox, runner=runner)
    assert out["steps"]["mirror"]["status"] == "skipped"
    assert "nope.py" in out["steps"]["mirror"]["reason"]
    assert runner.attempts("mirror") == 0
    assert out["failed_steps"] == []
    assert out["steps"]["xingyao_60m"]["status"] == "ok"


# ─── dry_run ───────────────────────────────────────────────────────

def test_dry_run_writes_state_without_any_side_effect(sandbox):
    runner = FakeRunner(hooks=success_hooks(sandbox))
    http = standard_http()
    out = run(sandbox, runner=runner, http=http, dry_run=True)

    assert runner.calls == [] and http.calls == []
    assert out["dry_run"] is True
    assert out["ok"] is True and out["failed_steps"] == []
    assert set(out["steps"]) == STEP_NAMES
    for name, record in out["steps"].items():
        assert record["status"] == "skipped"
        assert "dry_run" in record["reason"]
        assert record["attempts"] == 0
    assert out["steps"]["mirror"]["checks"]["script_exists"] is True
    assert out["steps"]["xingyao_daily"]["checks"]["base_url"] == "http://xingyao.test"
    written = json.loads(sandbox["state_file"].read_text(encoding="utf-8"))
    assert written["dry_run"] is True
    assert written["steps"]["xingyao_60m"]["status"] == "skipped"
    assert written["ran_at"].startswith(date.today().isoformat())


def test_dry_run_from_env_flag(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_DRY_RUN", "1")
    out = so.run_sync(runner=FakeRunner(), http=standard_http(), sleep=lambda _s: None)
    assert out["dry_run"] is True


def test_dry_run_reports_missing_prerequisites(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_XINGYAO_SYNC_SCRIPT", str(sandbox["tools"] / "gone.py"))
    out = run(sandbox, dry_run=True)
    checks = out["steps"]["xingyao_60m"]["checks"]
    assert checks["script_exists"] is False
    assert checks["script"] == str(sandbox["tools"] / "gone.py")
    assert out["steps"]["stockdb_updater"]["checks"]["configured"] is False
    assert out["steps"]["reconcile_snapshot"]["checks"]["base_url"] == "http://quantgpt.test"


def test_dry_run_false_overrides_env_flag(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_DRY_RUN", "1")
    runner = FakeRunner(hooks=success_hooks(sandbox))
    out = run(sandbox, runner=runner, dry_run=False)
    assert out["dry_run"] is False
    assert runner.attempts("mirror") == 1


# ─── 状态文件原子写 ────────────────────────────────────────────────

def test_state_file_write_leaves_no_temp_files(sandbox):
    run(sandbox)
    run(sandbox)
    assert sorted(p.name for p in sandbox["state"].iterdir()) == ["sync_status.json"]


def test_failed_replace_keeps_previous_state_file(sandbox, monkeypatch):
    _write_json(sandbox["state_file"], {"ran_at": "2026-12-04T18:00:00", "date": 20261204,
                                        "steps": {"mirror": {"status": "ok"}}})

    def boom(_src, _dst):
        raise OSError("磁盘忙")

    monkeypatch.setattr(so, "_replace_file", boom)
    out = run(sandbox)
    assert out["state_written"] is False
    assert out["state_error"] and "磁盘忙" in out["state_error"]
    old = json.loads(sandbox["state_file"].read_text(encoding="utf-8"))
    assert old["ran_at"] == "2026-12-04T18:00:00" and old["date"] == 20261204
    assert sorted(p.name for p in sandbox["state"].iterdir()) == ["sync_status.json"]


def test_state_file_is_valid_json_after_every_run(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_STOCKDB_UPDATER", "G:/ptrade/updater.exe -run")
    out = run(sandbox, runner=FakeRunner(hooks=dict(success_hooks(sandbox),
                                                    mirror=lambda _a: RuntimeError("boom"))))
    payload = json.loads(sandbox["state_file"].read_text(encoding="utf-8"))
    assert payload["steps"]["mirror"]["status"] == "failed"
    assert payload["failed_steps"] == ["mirror"]
    assert payload["ok"] is False


# ─── 调度开关（api_server） ────────────────────────────────────────

class FakeScheduler:
    def __init__(self) -> None:
        self.jobs: list[dict] = []

    def add_job(self, func, trigger=None, id=None, **kwargs) -> None:  # noqa: A002
        self.jobs.append({"func": func, "trigger": trigger, "id": id, **kwargs})

    def get_job(self, job_id):
        for job in self.jobs:
            if job["id"] == job_id:
                return type("J", (), {"next_run_time": None})()
        return None

    def job(self, job_id) -> dict | None:
        return next((j for j in self.jobs if j["id"] == job_id), None)


@pytest.fixture()
def clean_registry(monkeypatch):
    monkeypatch.setattr(scheduler_registry, "_job_meta", {})
    monkeypatch.setattr(scheduler_registry, "_job_history", {})
    monkeypatch.delenv("QUANTGPT_SYNC_ENABLED", raising=False)
    return scheduler_registry


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE"])
def test_sync_enabled_true_for_common_truthy_values(clean_registry, monkeypatch, value):
    monkeypatch.setenv("QUANTGPT_SYNC_ENABLED", value)
    assert so.sync_enabled() is True


@pytest.mark.parametrize("value", [None, "0", "false", "off", "maybe", ""])
def test_sync_enabled_defaults_to_off(clean_registry, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("QUANTGPT_SYNC_ENABLED", raising=False)
    else:
        monkeypatch.setenv("QUANTGPT_SYNC_ENABLED", value)
    assert so.sync_enabled() is False


def test_register_sync_job_only_when_enabled(clean_registry, monkeypatch):
    from zoneinfo import ZoneInfo

    cst = ZoneInfo("Asia/Shanghai")
    scheduler = FakeScheduler()

    assert api_server._register_sync_jobs(scheduler, cst) is False
    assert scheduler.jobs == []

    monkeypatch.setenv("QUANTGPT_SYNC_ENABLED", "1")
    assert api_server._register_sync_jobs(scheduler, cst) is True
    job = scheduler.job("data_sync")
    assert job is not None
    trigger = job["trigger"]
    assert type(trigger).__name__ == "CronTrigger"
    assert [str(expr) for expr in trigger.fields[5].expressions] == ["18"]
    assert [str(expr) for expr in trigger.fields[6].expressions] == ["0"]
    assert str(trigger.timezone) == "Asia/Shanghai"
    infos = {info["id"]: info for info in clean_registry.get_jobs_info()}
    assert infos["data_sync"]["schedule"] == "每天 18:00 CST"
    assert infos["data_sync"]["name"]


def test_lifespan_wires_the_sync_job():
    source = inspect.getsource(api_server.lifespan)
    assert "_register_sync_jobs(scheduler, CST)" in source


def test_job_records_success(clean_registry, monkeypatch):
    monkeypatch.setattr(so, "run_sync", lambda *a, **k: {"ok": True, "failed_steps": [], "steps": {}})
    asyncio.run(api_server._data_sync_job())
    history = clean_registry._job_history["data_sync"]
    assert history["last_status"] == "success" and history["last_error"] is None


def test_job_records_partial_when_a_step_failed(clean_registry, monkeypatch):
    monkeypatch.setattr(so, "run_sync", lambda *a, **k: {
        "ok": False, "failed_steps": ["mirror", "xingyao_daily"], "steps": {}})
    asyncio.run(api_server._data_sync_job())
    history = clean_registry._job_history["data_sync"]
    assert history["last_status"] == "partial"
    assert "mirror" in history["last_error"]


def test_job_catches_run_sync_exception(clean_registry, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("编排崩了")

    monkeypatch.setattr(so, "run_sync", boom)
    asyncio.run(api_server._data_sync_job())          # 不得抛出
    history = clean_registry._job_history["data_sync"]
    assert history["last_status"] == "failed"
    assert "编排崩了" in history["last_error"]


# ─── 与 /sync-status 端点的对接 ────────────────────────────────────

def _dh_client(sandbox, monkeypatch):
    monkeypatch.setattr(dh, "STATE_DIR", sandbox["state"])
    monkeypatch.setattr(dh, "MIRROR", sandbox["mirror"])
    monkeypatch.setattr(dh, "XINGYAO_DIR", sandbox["xingyao"])
    for cache in (dh._summary_cache, dh._diff_cache, dh._sources_cache, dh._compare_cache):
        cache.update(ts=0.0, data=None, key=None)
    return TestClient(api_server.app)


def test_sync_status_endpoint_reads_orchestrator_output(sandbox, monkeypatch):
    client = _dh_client(sandbox, monkeypatch)
    body = client.get("/api/v1/data-health/sync-status").json()
    assert body["sync_status"]["has_run"] is False

    hooks = success_hooks(sandbox)
    hooks["mirror"] = lambda _a: RuntimeError("mirror boom")
    run(sandbox, runner=FakeRunner(hooks=hooks))

    body = client.get("/api/v1/data-health/sync-status").json()
    ss = body["sync_status"]
    assert ss["has_run"] is True and ss["available"] is True
    assert ss["date"] == TODAY_INT
    assert set(ss["steps"]) == STEP_NAMES
    assert ss["steps"]["mirror"]["status"] == "failed"
    assert ss["steps"]["xingyao_60m"]["status"] == "ok"
    assert ss["steps"]["stockdb_updater"]["status"] == "skipped"
    assert ss["failed_steps"] == ["mirror"]
    assert body["expected_schedule"] == "18:00"


def test_sync_status_endpoint_after_dry_run(sandbox, monkeypatch):
    client = _dh_client(sandbox, monkeypatch)
    out = run(sandbox, dry_run=True)
    assert out["dry_run"] is True
    body = client.get("/api/v1/data-health/sync-status").json()
    ss = body["sync_status"]
    assert ss["has_run"] is True
    assert ss["failed_steps"] == []
    assert all(ss["steps"][name]["status"] == "skipped" for name in STEP_NAMES)


# ─── 真实干跑探针（默认 skip；QUANTGPT_SYNC_INTEGRATION=1 才跑）────

@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="真实干跑探针：QUANTGPT_SYNC_INTEGRATION=1 才跑")
def test_real_dry_run_writes_state_file():
    out = so.run_sync(dry_run=True)
    assert out["dry_run"] is True and out["state_written"] is True
    payload = json.loads(Path(out["state_path"]).read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert set(payload["steps"]) == STEP_NAMES
