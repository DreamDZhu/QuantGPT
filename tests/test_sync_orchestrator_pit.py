"""T34：18:00 编排的 PIT 增量步骤（fundamentals_pit）单测。

纪律：全部 mock —— 注入假 runner（顶替 subprocess.run）/ 假 http / 假 sleep，目录用 tmp_path
造 mirror·xingyao·state：**不联网、不跑真实脚本、不真跑 PIT 增量/全量、不碰真实数据根**。
对应 G:/ptrade/reports/计划_使用指南与PIT维护_v1.md §5.1/§5.2/§6 T34。

锁定的契约：
1. 步骤排在 reconcile_snapshot 之后，行情五步的名字/顺序/语义一字不改；
2. 子进程固定 `[sys.executable, '-m', 'quantgpt.pit_maintenance', '--incremental']`，cwd=仓库根，
   超时 incremental 900s / verify 300s / full 7200s（QUANTGPT_PIT_STEP_TIMEOUT 等可配）；
3. rc=0 → ok；rc=0 且输出报告 skip → skipped + verdict=skip；rc=2/3 → failed 但 optional；
   超时 → failed + timed_out + stderr 尾部。可选步骤失败只进 failed_optional_steps，
   顶层 ok 与其余五步不受影响；
4. 周日（ctx 日期 weekday=6）增量成功后跑 --verify；verify 非 0 才跑 --full；非周日不跑；
5. 状态文件里的该步含 status/duration_seconds/returncode/stdout_tail/verdict，健康页读得到。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quantgpt import api_server
from quantgpt import sync_orchestrator as so
from quantgpt.routes import data_health as dh

_TODAY = date.today()
_SUNDAY = _TODAY - timedelta(days=(_TODAY.weekday() - 6) % 7)   # 本周内不晚于今天的周日
_MONDAY = _SUNDAY + timedelta(days=1)
assert _SUNDAY.weekday() == 6 and _MONDAY.weekday() == 0
SUNDAY_STR = _SUNDAY.strftime("%Y%m%d")
MONDAY_STR = _MONDAY.strftime("%Y%m%d")
SUNDAY_INT = int(SUNDAY_STR)
MONDAY_INT = int(MONDAY_STR)

CORE_STEPS = ["stockdb_updater", "mirror", "xingyao_daily", "xingyao_60m", "reconcile_snapshot"]
PIT = so.STEP_FUNDAMENTALS_PIT
#: 该步状态记录必须有的字段（要求 3）。
PIT_RECORD_KEYS = {"status", "duration_seconds", "returncode", "stdout_tail", "verdict",
                   "optional", "reason", "error", "attempts", "substeps"}

SKIP_STDOUT = ('[pit_incremental] skip：面板 6349340 → 6349340 行（+0/-0）\n'
               '结果摘要: {"mode": "incremental", "ok": true, "skipped": true, '
               '"reason": "no_new_announcements"}')
APPLIED_STDOUT = ('[pit_incremental] 增量完成：面板 6349340 → 6349612 行（+272/-0）\n'
                  '结果摘要: {"mode": "incremental", "ok": true, "skipped": false}')


# ─── 假基础设施 ────────────────────────────────────────────────────

def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def mode_of(argv: list[str]) -> str | None:
    for flag in ("--incremental", "--verify", "--full"):
        if flag in argv:
            return flag.lstrip("-")
    return None


def step_of(argv: list[str]) -> str:
    joined = " ".join(argv)
    if "pit_maintenance" in joined:
        return PIT
    if "build_mirror" in joined:
        return "mirror"
    if "xingyao_sync" in joined:
        return "xingyao_60m"
    return "custom"


class FakeCompleted:
    def __init__(self, argv: list[str], returncode: int = 0,
                 stdout: str = "ok", stderr: str = "") -> None:
        self.args = argv
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Runner:
    """按 PIT 模式脚本化的假子进程：script[mode] = {returncode, stdout, stderr} 或 {"timeout": True}。

    行情五步的假成功副作用（写回 meta.json）与 test_sync_orchestrator.py 同一做法。
    """

    def __init__(self, script: dict[str, dict] | None = None, env: dict | None = None,
                 trace: list[str] | None = None) -> None:
        self.script = script or {}
        self.env = env or {}
        self.trace = trace if trace is not None else []
        self.calls: list[tuple[list[str], float, str | None]] = []

    def attempts(self, mode: str) -> int:
        return sum(1 for argv, _t, _c in self.calls if step_of(argv) == PIT and mode_of(argv) == mode)

    def argv_for(self, mode: str) -> list[list[str]]:
        return [argv for argv, _t, _c in self.calls if step_of(argv) == PIT and mode_of(argv) == mode]

    def timeouts_for(self, mode: str) -> list[float]:
        return [timeout for argv, timeout, _c in self.calls
                if step_of(argv) == PIT and mode_of(argv) == mode]

    def cwd_for(self, mode: str) -> list[str | None]:
        return [c for argv, _t, c in self.calls if step_of(argv) == PIT and mode_of(argv) == mode]

    def modes_called(self) -> list[str]:
        return [mode_of(argv) for argv, _t, _c in self.calls if step_of(argv) == PIT]

    def __call__(self, argv: Any, timeout: float, *, cwd: str | None = None) -> FakeCompleted:
        argv = [str(a) for a in argv]
        self.calls.append((argv, float(timeout), cwd))
        step = step_of(argv)
        self.trace.append(f"subprocess:{PIT}:{mode_of(argv)}" if step == PIT else f"subprocess:{step}")
        if step == "mirror" and self.env:
            _write_json(self.env["mirror_meta"], {
                "built_at": "x", "total_rows": 6000, "files": 8113,
                "stats": {"mode": "incremental", "codes_written": 8113, "rows_total": 6000,
                          "rows_new": 4321}})
            return FakeCompleted(argv)
        if step == "xingyao_60m" and self.env:
            _write_json(self.env["xy_meta"], {"built_at": "x", "files": 5, "rows": 1000})
            return FakeCompleted(argv)
        spec = self.script.get(mode_of(argv) or "", {})
        if spec.get("timeout"):
            raise subprocess.TimeoutExpired(cmd=" ".join(argv), timeout=timeout,
                                           output="", stderr="构建到一半被 killed（stderr 尾部）")
        return FakeCompleted(argv, int(spec.get("returncode", 0)),
                             spec.get("stdout", "ok"), spec.get("stderr", ""))


class HTTP:
    def __init__(self, trace: list[str] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.trace = trace if trace is not None else []

    def count(self, method: str, path: str) -> int:
        return sum(1 for m, p in self.calls if m == method and p == path)

    def paths(self) -> list[str]:
        return [p for _m, p in self.calls]

    def __call__(self, method: str, url: str, timeout: float) -> Any:
        from urllib.parse import urlsplit

        path = urlsplit(url).path
        self.calls.append((method, path))
        self.trace.append(f"http:{method} {path}")
        if path == "/v1/sync/status":
            return {"ok": True, "data": {"settle": {"closed_through": 29991231}}}
        if path == "/api/v1/data-health/compare":
            return {"available": True, "reason": None, "date": MONDAY_INT, "codes_requested": 120,
                    "sample_codes": 118, "rows_compared": 118, "flagged_over_1pct": 0,
                    "close": {"n": 118, "median": 0.0}, "volume": {"n": 118}, "amount": {"n": 118}}
        raise AssertionError(f"未预置路由 {method} {path}")


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """干净 env + tmp 数据根（镜像/星耀/state 都指向 tmp，不碰真实数据根）。"""
    for name in list(os.environ):
        if name.startswith("QUANTGPT_SYNC") or name.startswith("QUANTGPT_PIT") \
                or name == "QUANTGPT_STOCKDB_UPDATER":
            monkeypatch.delenv(name, raising=False)
    dirs = {k: tmp_path / k for k in ("mirror", "xingyao", "state", "tools")}
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", str(dirs["mirror"]))
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(dirs["xingyao"]))
    monkeypatch.setenv("QUANTGPT_STATE_DIR", str(dirs["state"]))
    monkeypatch.setenv("XINGYAO_BASE_URL", "http://xingyao.test")
    monkeypatch.setenv("QUANTGPT_API_BASE_URL", "http://quantgpt.test")
    for name in ("build_mirror.py", "xingyao_sync.py"):
        (dirs["tools"] / name).write_text("# fake\n", encoding="utf-8")
    monkeypatch.setenv("QUANTGPT_MIRROR_SCRIPT", str(dirs["tools"] / "build_mirror.py"))
    monkeypatch.setenv("QUANTGPT_XINGYAO_SYNC_SCRIPT", str(dirs["tools"] / "xingyao_sync.py"))
    _write_json(dirs["mirror"] / "meta.json", {"built_at": "x", "total_rows": 1000,
                                               "stats": {"rows_total": 1000, "rows_new": 0}})
    _write_json(dirs["xingyao"] / "meta.json", {"built_at": "x", "files": 5, "rows": 900})
    return {"tmp": tmp_path, **dirs, "state_file": dirs["state"] / "sync_status.json",
            "mirror_meta": dirs["mirror"] / "meta.json", "xy_meta": dirs["xingyao"] / "meta.json"}


def run(env: dict, *, script: dict[str, dict] | None = None, date_arg: str = MONDAY_STR,
        **kwargs) -> tuple[dict, Runner, HTTP]:
    trace: list[str] = []                      # runner 与 http 共用：真实执行顺序
    runner = Runner(script=script, env=env, trace=trace)
    http = HTTP(trace=trace)
    out = so.run_sync(date=date_arg, runner=runner, http=http,
                      sleep=lambda _s: None, **kwargs)
    return out, runner, http


def pit_step(out: dict) -> dict:
    return out["steps"][PIT]


# ─── 1) 步骤位置与「行情五步不变」 ─────────────────────────────────

def test_step_order_market_five_steps_unchanged_and_pit_last():
    assert list(so.STEP_ORDER[:5]) == CORE_STEPS
    assert so.STEP_ORDER[5] == PIT
    assert so.OPTIONAL_STEPS == {PIT}
    assert so.STEP_TITLES[PIT]
    for name in CORE_STEPS:
        assert name in so.STEP_FUNCS          # 五个行情步骤的实现函数一个都没动


def test_pit_runs_after_reconcile_snapshot_in_live_order(sandbox):
    out, runner, http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT}})
    # 真实执行顺序：行情五步一字不动，PIT 增量排在对账快照之后
    assert runner.trace == [
        "subprocess:mirror",
        "http:GET /v1/sync/status",
        "subprocess:xingyao_60m",
        "http:GET /api/v1/data-health/compare",
        f"subprocess:{PIT}:incremental",
    ]
    assert http.paths() == ["/v1/sync/status", "/api/v1/data-health/compare"]
    assert runner.modes_called() == ["incremental"]
    assert out["steps"]["mirror"]["status"] == "ok"
    assert out["steps"]["reconcile_snapshot"]["status"] == "ok"
    assert out["ok"] is True and out["failed_steps"] == []


def test_pit_step_can_be_disabled_by_env(sandbox, monkeypatch):
    monkeypatch.setenv("QUANTGPT_SYNC_STEP_FUNDAMENTALS_PIT", "0")
    out, runner, _http = run(sandbox)
    assert pit_step(out)["status"] == "skipped"
    assert "关闭该步" in pit_step(out)["reason"]
    assert pit_step(out)["attempts"] == 0
    assert runner.modes_called() == []
    assert out["ok"] is True


# ─── 2) 命令形态、cwd 与超时 ───────────────────────────────────────

def test_incremental_argv_module_and_cwd(sandbox):
    out, runner, _http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT}})
    expected = [sys.executable, "-m", "quantgpt.pit_maintenance", "--incremental"]
    assert runner.argv_for("incremental") == [expected]
    assert runner.cwd_for("incremental") == [str(so.repo_root())]
    assert (Path(runner.cwd_for("incremental")[0]) / "quantgpt" / "pit_maintenance.py").is_file()


def test_pit_timeouts_default_and_override(sandbox, monkeypatch):
    assert so.DEFAULT_PIT_TIMEOUT == 900.0
    assert so.DEFAULT_PIT_VERIFY_TIMEOUT == 300.0
    assert so.DEFAULT_PIT_FULL_TIMEOUT == 7200.0
    out, runner, _http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT}},
                             date_arg=SUNDAY_STR)
    assert runner.timeouts_for("incremental") == [900.0]
    assert runner.timeouts_for("verify") == [300.0]

    monkeypatch.setenv("QUANTGPT_PIT_STEP_TIMEOUT", "42.5")
    monkeypatch.setenv("QUANTGPT_PIT_VERIFY_TIMEOUT", "11")
    out2, runner2, _h2 = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT}},
                             date_arg=SUNDAY_STR)
    assert runner2.timeouts_for("incremental") == [42.5]
    assert runner2.timeouts_for("verify") == [11.0]
    assert pit_step(out2)["timeouts"]["incremental"] == 42.5


# ─── 3) 工作日：只跑增量 ───────────────────────────────────────────

def test_weekday_runs_incremental_only(sandbox):
    out, runner, _http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT}},
                             date_arg=MONDAY_STR)
    step = pit_step(out)
    assert runner.modes_called() == ["incremental"]
    assert runner.argv_for("verify") == [] and runner.argv_for("full") == []
    assert step["status"] == "ok"
    assert step["verdict"] == "incremental"
    assert step["optional"] is True
    assert step["weekday"] == 0 and step["weekly_verify"] is False
    assert step["returncode"] == 0
    assert APPLIED_STDOUT in step["stdout_tail"]
    assert step["substeps"][0]["mode"] == "incremental"
    assert step["duration_seconds"] >= 0.0
    assert out["ok"] is True and out["failed_steps"] == [] and out["failed_optional_steps"] == []


def test_sunday_ctx_date_sets_weekly_verify_flag(sandbox):
    out, _runner, _http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT}},
                              date_arg=SUNDAY_STR)
    assert pit_step(out)["weekday"] == 6
    assert pit_step(out)["weekly_verify"] is True


# ─── 4) skip 判定（含假阳性守卫） ──────────────────────────────────

def test_incremental_skip_marks_skipped_with_reason(sandbox):
    out, runner, _http = run(sandbox, script={"incremental": {"stdout": SKIP_STDOUT}})
    step = pit_step(out)
    assert step["status"] == "skipped"
    assert step["verdict"] == "skip"
    assert step["skip_detected"] is True
    assert step["returncode"] == 0
    assert "本轮没有新公告" in step["reason"]
    assert step["attempts"] == 1                      # 真的跑了子进程，不是「没执行」
    assert runner.attempts("incremental") == 1
    assert out["ok"] is True and out["failed_steps"] == []


def test_skipped_false_output_is_not_read_as_skip(sandbox):
    """`"skipped": false` 里也含 "skip" 子串——判定必须走 PIT_SKIP_MARKERS，不能匹配裸串。"""
    out, _runner, _http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT}})
    step = pit_step(out)
    assert "skip" in step["stdout_tail"]
    assert step["status"] == "ok" and step["verdict"] == "incremental"
    assert step["skip_detected"] is False


# ─── 5) 周日：增量后校验，校验不一致才全量 ─────────────────────────

def test_sunday_runs_verify_after_incremental(sandbox):
    out, runner, _http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT},
                                              "verify": {"stdout": "verify ok"}},
                            date_arg=SUNDAY_STR)
    step = pit_step(out)
    assert runner.modes_called() == ["incremental", "verify"]
    assert runner.argv_for("verify") == [[sys.executable, "-m", "quantgpt.pit_maintenance", "--verify"]]
    assert step["verdict"] == "verify"
    assert step["status"] == "ok"
    assert "--verify 通过" in step["reason"]
    assert [s["mode"] for s in step["substeps"]] == ["incremental", "verify"]
    assert step["returncode"] == 0            # 最后一个模式的返回码
    assert out["ok"] is True and out["failed_steps"] == []


def test_sunday_verify_runs_even_when_incremental_skipped(sandbox):
    out, runner, _http = run(sandbox, script={"incremental": {"stdout": SKIP_STDOUT},
                                              "verify": {"stdout": "ok"}}, date_arg=SUNDAY_STR)
    assert runner.modes_called() == ["incremental", "verify"]
    assert pit_step(out)["verdict"] == "verify" and pit_step(out)["status"] == "ok"


def test_sunday_verify_failure_triggers_full(sandbox):
    out, runner, _http = run(sandbox, script={
        "incremental": {"stdout": APPLIED_STDOUT},
        "verify": {"returncode": 2, "stderr": "校验不通过：前视违规 3"},
        "full": {"stdout": "全量重建完成"},
    }, date_arg=SUNDAY_STR)
    step = pit_step(out)
    assert runner.modes_called() == ["incremental", "verify", "full"]
    assert runner.argv_for("full") == [[sys.executable, "-m", "quantgpt.pit_maintenance", "--full"]]
    assert runner.timeouts_for("full") == [7200.0]
    assert step["verdict"] == "full"
    assert step["status"] == "ok"                      # 全量成功＝问题已修复
    assert step["returncode"] == 0
    assert any("verify 返回码 2" in w for w in step["warnings"])
    assert out["ok"] is True and out["failed_steps"] == [] and out["failed_optional_steps"] == []


def test_sunday_full_failure_is_warning_only(sandbox, caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="quantgpt.sync_orchestrator"):
        out, runner, _http = run(sandbox, script={
            "incremental": {"stdout": APPLIED_STDOUT},
            "verify": {"returncode": 2, "stderr": "覆盖率与 meta 不一致"},
            "full": {"returncode": 2, "stderr": "rebuild_pit_panel 失败"},
        }, date_arg=SUNDAY_STR)
    step = pit_step(out)
    assert runner.modes_called() == ["incremental", "verify", "full"]
    assert step["status"] == "failed" and step["optional"] is True
    assert step["verdict"] == "full"
    assert any("全量重建失败" in w and "仅告警" in w for w in step["warnings"])
    # full 失败只是可选步骤的告警：不改变顶层 ok、不进 failed_steps、其余五步照旧
    assert out["ok"] is True
    assert out["failed_steps"] == []
    assert out["failed_optional_steps"] == [PIT]
    assert out["steps"]["mirror"]["status"] == "ok"
    assert out["steps"]["reconcile_snapshot"]["status"] == "ok"
    # 只允许 warning 级日志，不得升级成 error
    assert all(record.levelno < logging.ERROR for record in caplog.records
               if "fundamentals_pit" in record.getMessage())


def test_weekday_never_touches_verify_or_full(sandbox):
    """非周日：即使配了会失败的 verify，也绝不跑 verify/full。"""
    out, runner, _http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT},
                                              "verify": {"returncode": 2}}, date_arg=MONDAY_STR)
    assert runner.modes_called() == ["incremental"]
    assert pit_step(out)["verdict"] == "incremental"


def test_sunday_verify_skipped_when_incremental_failed(sandbox):
    out, runner, _http = run(sandbox, script={"incremental": {"returncode": 2, "stderr": "无基线面板"}},
                            date_arg=SUNDAY_STR)
    assert runner.modes_called() == ["incremental"]     # 增量成功才校验
    assert pit_step(out)["status"] == "failed"
    assert pit_step(out)["verdict"] == "incremental"


# ─── 6) 失败隔离：rc 映射 / 超时 / 不拖垮 data_sync ────────────────

@pytest.mark.parametrize("rc, needle", [(2, "2=有错误"), (3, ".build.lock")])
def test_rc_two_and_three_map_to_optional_failure(sandbox, rc, needle):
    out, runner, _http = run(sandbox, script={"incremental": {"returncode": rc,
                                                              "stderr": f"退出码 {rc} 的原因"}})
    step = pit_step(out)
    assert step["status"] == "failed" and step["optional"] is True
    assert step["returncode"] == rc
    assert step["verdict"] == "incremental"
    assert step["stderr_tail"].endswith(f"退出码 {rc} 的原因")
    assert needle in step["error"]
    assert "可选步骤" in step["error"]
    assert runner.attempts("incremental") == 1          # 只跑一次，不重试
    assert out["ok"] is True
    assert out["failed_steps"] == []
    assert out["failed_optional_steps"] == [PIT]
    for name in CORE_STEPS:
        assert out["steps"][name]["status"] in {"ok", "skipped"}


def test_timeout_records_timed_out_and_stderr_tail(sandbox):
    out, runner, _http = run(sandbox, script={"incremental": {"timeout": True}})
    step = pit_step(out)
    assert step["status"] == "failed" and step["optional"] is True
    assert step["timed_out"] is True
    assert step["returncode"] is None
    assert step["substeps"][0]["timed_out"] is True
    assert "超时" in step["error"] and "900" in step["error"]
    assert "stderr 尾部" in step["error"]
    assert runner.attempts("incremental") == 1
    assert out["ok"] is True and out["failed_steps"] == []
    assert out["failed_optional_steps"] == [PIT]
    assert out["steps"]["reconcile_snapshot"]["status"] == "ok"


def test_pit_failure_does_not_drag_data_sync_down(sandbox):
    """整条 data_sync 必须仍然 ok=True：PIT 失败只是可选步骤。"""
    out, _runner, _http = run(sandbox, script={"incremental": {"returncode": 2, "stderr": "boom"}})
    assert out["ok"] is True
    assert out["failed_steps"] == []
    assert out["failed_optional_steps"] == [PIT]
    assert out["steps"]["mirror"]["status"] == "ok"
    assert out["steps"]["xingyao_60m"]["status"] == "ok"
    assert out["steps"]["reconcile_snapshot"]["status"] == "ok"
    assert json.loads(sandbox["state_file"].read_text(encoding="utf-8"))["ok"] is True


def test_market_step_failure_still_blocks(sandbox):
    """对照：行情步骤失败仍然进 failed_steps、仍然让 ok=False（T34 没改这条语义）。"""
    class MirrorBoom(Runner):
        def __call__(self, argv, timeout, *, cwd=None):
            argv = [str(a) for a in argv]
            self.calls.append((argv, float(timeout), cwd))
            if "build_mirror" in " ".join(argv):
                raise RuntimeError("build_mirror 崩了")
            return super().__call__(argv, timeout, cwd=cwd)

    runner = MirrorBoom(script={"incremental": {"stdout": APPLIED_STDOUT}}, env=sandbox)
    http = HTTP()
    out = so.run_sync(date=MONDAY_STR, runner=runner, http=http, sleep=lambda _s: None)
    assert out["failed_steps"] == ["mirror"]
    assert out["ok"] is False


def test_record_shape_is_stable_when_the_subprocess_cannot_start(sandbox):
    """连子进程都起不来（解释器/模块问题）也必须留下同一套字段。"""
    class BoomRunner(Runner):
        def __call__(self, argv, timeout, *, cwd=None):
            argv = [str(a) for a in argv]
            self.calls.append((argv, float(timeout), cwd))
            self.trace.append(f"subprocess:{PIT}:{mode_of(argv)}")
            if "pit_maintenance" in " ".join(argv):
                raise FileNotFoundError("解释器不可用")
            return super().__call__(argv, timeout, cwd=cwd)

    trace: list[str] = []
    runner = BoomRunner(script={"incremental": {"stdout": APPLIED_STDOUT}}, env=sandbox, trace=trace)
    out = so.run_sync(date=MONDAY_STR, runner=runner, http=HTTP(trace=trace), sleep=lambda _s: None)
    step = pit_step(out)
    assert PIT_RECORD_KEYS <= set(step), sorted(PIT_RECORD_KEYS - set(step))
    assert step["status"] == "failed" and step["optional"] is True
    assert step["returncode"] is None and step["stdout_tail"] == "" and step["stderr_tail"] == ""
    assert step["timed_out"] is False and step["verdict"] == "incremental"
    assert "FileNotFoundError" in step["error"] and "解释器不可用" in step["error"]
    assert out["ok"] is True and out["failed_steps"] == []
    assert out["failed_optional_steps"] == [PIT]
    assert json.loads(sandbox["state_file"].read_text(encoding="utf-8"))["ok"] is True


# ─── 7) 状态文件与健康页 ───────────────────────────────────────────

def test_state_file_carries_full_pit_record(sandbox):
    out, _runner, _http = run(sandbox, script={"incremental": {"stdout": APPLIED_STDOUT}},
                              date_arg=SUNDAY_STR)
    written = json.loads(sandbox["state_file"].read_text(encoding="utf-8"))
    step = written["steps"][PIT]
    assert PIT_RECORD_KEYS <= set(step), sorted(PIT_RECORD_KEYS - set(step))
    assert step["verdict"] in {"incremental", "skip", "verify", "full"}
    assert isinstance(step["duration_seconds"], float) and step["duration_seconds"] >= 0.0
    assert isinstance(step["stdout_tail"], str)
    assert step["optional"] is True
    assert written["failed_steps"] == [] and written["failed_optional_steps"] == []
    assert {k: v for k, v in out.items()
            if k not in {"state_written", "state_path", "state_error"}} == written


def _dh_client(sandbox, monkeypatch):
    monkeypatch.setattr(dh, "STATE_DIR", sandbox["state"])
    monkeypatch.setattr(dh, "MIRROR", sandbox["mirror"])
    monkeypatch.setattr(dh, "XINGYAO_DIR", sandbox["xingyao"])
    for cache in (dh._summary_cache, dh._diff_cache, dh._sources_cache, dh._compare_cache):
        cache.update(ts=0.0, data=None, key=None)
    return TestClient(api_server.app)


def test_health_page_can_read_the_pit_step(sandbox, monkeypatch):
    run(sandbox, script={"incremental": {"returncode": 3, "stderr": "构建锁被占"}})
    client = _dh_client(sandbox, monkeypatch)
    ss = client.get("/api/v1/data-health/sync-status").json()["sync_status"]
    assert ss["has_run"] is True
    assert PIT in ss["steps"]
    assert ss["steps"][PIT]["status"] == "failed"
    assert ss["steps"][PIT]["optional"] is True
    assert ss["steps"][PIT]["verdict"] == "incremental"
    assert ss["failed_steps"] == []                    # 可选失败不算同步失败
    assert ss["failed_optional_steps"] == [PIT]


def test_dry_run_checks_prerequisites_without_subprocess(sandbox):
    out, runner, http = run(sandbox, dry_run=True)
    step = pit_step(out)
    assert runner.modes_called() == [] and runner.calls == [] and http.calls == []
    assert step["status"] == "skipped" and step["attempts"] == 0
    assert "dry_run" in step["reason"]
    checks = step["checks"]
    assert checks["module"] == "quantgpt.pit_maintenance"
    assert checks["configured"] is True
    assert checks["command"] == [sys.executable, "-m", "quantgpt.pit_maintenance", "--incremental"]
    assert checks["cwd"] == str(so.repo_root())
    assert checks["timeouts"] == {"incremental": 900.0, "verify": 300.0, "full": 7200.0}


# ─── 8) 直接调用步骤实现（验收：直接调 _step_fundamentals_pit 不报错）─

def test_step_function_direct_call_mock(sandbox):
    ctx = so.Ctx(date_int=MONDAY_INT, dry_run=False,
                 runner=Runner(script={"incremental": {"stdout": APPLIED_STDOUT}}, env=sandbox),
                 http=HTTP(), sleep=lambda _s: None)
    record = so._step_fundamentals_pit(ctx)            # 不抛异常
    assert record["status"] == "ok" and record["verdict"] == "incremental"
    assert record["optional"] is True

    run_through_runner = so._run_step(PIT, ctx)         # 经 _run_step 也不抛
    assert run_through_runner["optional"] is True
    assert isinstance(run_through_runner["duration_seconds"], float)


def test_step_function_direct_call_dry_run(sandbox):
    ctx = so.Ctx(date_int=SUNDAY_INT, dry_run=True, runner=Runner(), http=HTTP(),
                 sleep=lambda _s: None)
    record = so._step_dry(PIT, ctx)
    assert record["status"] == "skipped"
    assert record["checks"]["weekly_verify"] is True
    assert record["checks"]["timeouts"]["verify"] == 300.0


def test_scheduler_registration_still_data_sync_1800_with_pit_description(monkeypatch):
    """重启后 /api/v1/admin/scheduled-jobs 仍是 data_sync 18:00，描述含新步骤。"""
    from zoneinfo import ZoneInfo

    from quantgpt import scheduler_registry

    class FakeScheduler:
        def __init__(self) -> None:
            self.jobs: list[dict] = []

        def add_job(self, func, trigger=None, id=None, **kwargs) -> None:  # noqa: A002
            self.jobs.append({"func": func, "trigger": trigger, "id": id, **kwargs})

    monkeypatch.setattr(scheduler_registry, "_job_meta", {})
    monkeypatch.setattr(scheduler_registry, "_job_history", {})
    monkeypatch.setenv("QUANTGPT_SYNC_ENABLED", "1")
    scheduler = FakeScheduler()
    assert api_server._register_sync_jobs(scheduler, ZoneInfo("Asia/Shanghai")) is True
    job = next(j for j in scheduler.jobs if j["id"] == "data_sync")
    assert type(job["trigger"]).__name__ == "CronTrigger"
    assert [str(expr) for expr in job["trigger"].fields[5].expressions] == ["18"]
    assert [str(expr) for expr in job["trigger"].fields[6].expressions] == ["0"]
    infos = {i["id"]: i for i in scheduler_registry.get_jobs_info()}
    assert infos["data_sync"]["schedule"] == "每天 18:00 CST"
    assert "PIT" in infos["data_sync"]["description"]
