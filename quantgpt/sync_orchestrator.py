"""每日 18:00 三源增量同步编排（T7）。

编排顺序（每一步独立 try/except、独立超时与重试，失败不阻断后续）::

    1. stockdb_updater     [可选] 上游数据更新（env `QUANTGPT_STOCKDB_UPDATER` 指定的命令；未配置即 skipped）
    2. mirror              `build_mirror.py --incremental`（stockdb → 本地 parquet 镜像）
    3. xingyao_daily       星耀 daily 状态校验：`GET /v1/sync/status` 的 `closed_through` 必须是今日或更新；
                           落后则 `POST /v1/sync/run?job=daily` **一次** 并复查，仍落后即 failed
    4. xingyao_60m         `xingyao_sync.py daily-60m --date <yyyymmdd>`（星耀 60 分钟线当日增量）
    5. reconcile_snapshot  调本机 `GET /api/v1/data-health/compare?sample=N`，把对账 summary 落进状态

结果写 `data/state/sync_status.json`（原子写：临时文件 + `os.replace`；写失败**保留旧文件**），
由 `quantgpt/routes/data_health.py` 的 `/api/v1/data-health/sync-status` 读取。

边界纪律：
- 单步失败只记 `status=failed` + `error`/`reason`，后续步骤照旧执行；顶层 `ok=false`、`failed_steps` 列出失败步。
- 超时：子进程默认 1800s、HTTP 默认 60s；到点即失败（不挂起）。
- 重试：默认共 3 次尝试、退避 2/4 秒（只在失败之间 sleep）；缺脚本/缺配置属于「不可执行」，
  记 `skipped` 且不重试（把「配置问题」和「跑了但失败」分开，避免把确定性失败伪装成限流）。
- `dry_run`：只校验各步前提（脚本是否存在、命令/地址是否配置），不做任何子进程或网络调用，仍写状态文件。

环境开关（全部可选，默认不启用同步）::

    QUANTGPT_SYNC_ENABLED            调度注册开关（api_server 只在 =1 时注册 18:00 任务；默认关）
    QUANTGPT_SYNC_DRY_RUN            =1 时 dry_run（只校验与写状态）
    QUANTGPT_SYNC_DATE               可覆盖编排日期（一般由 run_sync(date=...) 传入）
    QUANTGPT_STOCKDB_UPDATER         第 1 步命令（未配置即 skipped）
    QUANTGPT_SYNC_STEP_<STEP>=0      关闭某一步（STEP ∈ STOCKDB_UPDATER/MIRROR/XINGYAO_DAILY/XINGYAO_60M/RECONCILE_SNAPSHOT）
    QUANTGPT_SYNC_CMD_<STEP>         用指定命令替代内置命令（第 3/5 步不适用）
    QUANTGPT_SYNC_TIMEOUT            子进程超时秒（默认 1800）
    QUANTGPT_SYNC_HTTP_TIMEOUT       HTTP 超时秒（默认 60）
    QUANTGPT_SYNC_RETRIES            每步尝试次数（默认 3）
    QUANTGPT_SYNC_BACKOFF            退避基数秒（默认 2，指数 2/4）
    QUANTGPT_SYNC_SAMPLE             对账样本数（默认 120）
    QUANTGPT_SYNC_STATE_FILE         状态文件全路径覆盖（默认 <data>/state/sync_status.json）
    QUANTGPT_MIRROR_DIR / QUANTGPT_XINGYAO_DIR / QUANTGPT_STATE_DIR  数据根（与 data_health 一致）
    QUANTGPT_MIRROR_SCRIPT / QUANTGPT_XINGYAO_SYNC_SCRIPT             构建脚本路径
    XINGYAO_BASE_URL                 星耀服务地址（显式置空即跳过第 3 步）
    QUANTGPT_API_BASE_URL            本服务地址（对账快照调用目标，默认 http://127.0.0.1:8003）
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date as _date
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

logger = logging.getLogger("quantgpt.sync_orchestrator")

STATE_FILE_NAME = "sync_status.json"
PAYLOAD_VERSION = 1
SCHEDULE = "18:00"

#: 步骤名（也是状态文件里的 steps 键、env 开关后缀）。
STEP_STOCKDB_UPDATER = "stockdb_updater"
STEP_MIRROR = "mirror"
STEP_XINGYAO_DAILY = "xingyao_daily"
STEP_XINGYAO_60M = "xingyao_60m"
STEP_RECONCILE = "reconcile_snapshot"
STEP_ORDER: tuple[str, ...] = (STEP_STOCKDB_UPDATER, STEP_MIRROR, STEP_XINGYAO_DAILY,
                               STEP_XINGYAO_60M, STEP_RECONCILE)
STEP_TITLES: dict[str, str] = {
    STEP_STOCKDB_UPDATER: "stockdb 上游同步（可选）",
    STEP_MIRROR: "stockdb → 镜像增量构建",
    STEP_XINGYAO_DAILY: "星耀 daily 收盘校验",
    STEP_XINGYAO_60M: "星耀 60 分钟线当日增量",
    STEP_RECONCILE: "星耀 ↔ 镜像对账快照",
}

STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

DEFAULT_SUBPROCESS_TIMEOUT = 1800.0
DEFAULT_HTTP_TIMEOUT = 60.0
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 2.0
DEFAULT_SAMPLE = 120

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_DEFAULT_DATA_ROOT = r"G:/ptrade/data"
_DEFAULT_TOOLS = r"G:/ptrade/tools/market_data"


class StepError(Exception):
    """某一步失败的唯一出口：携带该步已积累的 record，保证部分结果不被丢掉。"""

    def __init__(self, record: dict, message: str) -> None:
        super().__init__(message)
        self.record = record
        self.message = message


# ─── env / 路径 ────────────────────────────────────────────────────

def _env(name: str, default: str = "") -> str:
    raw = os.environ.get(name)
    return default if raw is None else raw


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUE_VALUES


def _env_off(name: str) -> bool:
    """显式设成 0/false/off 即「关掉」；未设置/空串保持默认（开）。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return False
    return raw.strip().lower() not in _TRUE_VALUES


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return float(default)
    try:
        return float(raw)
    except ValueError:
        logger.warning("环境变量 %s=%r 不是数字，用默认 %s", name, raw, default)
        return float(default)


def sync_enabled() -> bool:
    """调度开关：只有 `QUANTGPT_SYNC_ENABLED` 为真值才注册 18:00 任务（默认关）。"""
    return _env_flag("QUANTGPT_SYNC_ENABLED", False)


def dry_run_requested() -> bool:
    return _env_flag("QUANTGPT_SYNC_DRY_RUN", False)


def step_switch(name: str) -> str:
    return f"QUANTGPT_SYNC_STEP_{name.upper()}"


def step_enabled(name: str) -> bool:
    return not _env_off(step_switch(name))


def _url_env(name: str, fallback_name: str, default: str) -> str:
    """显式设成空串 = 明确禁用该源；未设置才用默认值。"""
    if name in os.environ:
        return os.environ[name].strip().rstrip("/")
    legacy = _env(fallback_name).strip()
    return (legacy or default).rstrip("/")


def xingyao_base_url() -> str:
    return _url_env("XINGYAO_BASE_URL", "XY_BASE", "http://localhost:8686")


def self_base_url() -> str:
    return _url_env("QUANTGPT_API_BASE_URL", "QUANTGPT_BASE_URL", "http://127.0.0.1:8003")


def mirror_dir() -> Path:
    return Path(_env("QUANTGPT_MIRROR_DIR", _DEFAULT_DATA_ROOT + "/mirror"))


def xingyao_dir() -> Path:
    return Path(_env("QUANTGPT_XINGYAO_DIR", _DEFAULT_DATA_ROOT + "/xingyao"))


def state_dir() -> Path:
    raw = _env("QUANTGPT_STATE_DIR").strip()
    if raw:
        return Path(raw)
    return mirror_dir().parent / "state"


def state_file() -> Path:
    raw = _env("QUANTGPT_SYNC_STATE_FILE").strip()
    return Path(raw) if raw else state_dir() / STATE_FILE_NAME


def mirror_script() -> Path:
    return Path(_env("QUANTGPT_MIRROR_SCRIPT", _DEFAULT_TOOLS + "/build_mirror.py"))


def xingyao_sync_script() -> Path:
    return Path(_env("QUANTGPT_XINGYAO_SYNC_SCRIPT", _DEFAULT_TOOLS + "/xingyao_sync.py"))


def _split_command(command: str) -> list[str]:
    """把 env 里的命令串拆成 argv（Windows 反斜杠路径必须原样保留）。"""
    if os.name == "nt":
        return [token.strip('"') for token in shlex.split(command, posix=False) if token.strip('"')]
    return [token for token in shlex.split(command) if token]


def _as_int(value: Any) -> int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number)


def normalize_date(value: Any) -> int:
    """任意日期表示 → yyyymmdd 整数；None 即今天。"""
    if value is None:
        return int(_date.today().strftime("%Y%m%d"))
    if isinstance(value, (_date, datetime)):
        return int(value.strftime("%Y%m%d"))
    direct = _as_int(value)
    if direct is not None and 19000101 <= direct <= 21001231:
        return direct
    text = str(value).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(datetime.strptime(text[: len(fmt) + 2].strip(), fmt).strftime("%Y%m%d"))
        except ValueError:
            continue
    raise ValueError(f"无法解析日期: {value!r}")


def _read_json(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _meta_payload(raw: Any) -> dict:
    return dict(raw) if isinstance(raw, Mapping) else {}


def _mirror_meta_path() -> Path:
    return mirror_dir() / "meta.json"


def _xy_meta_candidates() -> list[Path]:
    root = xingyao_dir()
    return [root / "meta.json", root / "60m" / "meta.json"]


def _read_xy_meta() -> dict:
    for candidate in _xy_meta_candidates():
        payload = _read_json(candidate)
        if payload:
            return _meta_payload(payload)
    return {}


def _mirror_rows_new(before: Any, after: Any) -> int | None:
    """镜像新增行数：优先 meta.json 的 stats.rows_new，否则用 total_rows 差值。"""
    stats = _meta_payload(after).get("stats")
    rows_new = _as_int((stats or {}).get("rows_new")) if isinstance(stats, Mapping) else None
    if rows_new is not None:
        return rows_new
    after_rows = _as_int(_meta_payload(after).get("total_rows") or _meta_payload(after).get("rows"))
    before_rows = _as_int(_meta_payload(before).get("total_rows") or _meta_payload(before).get("rows"))
    if after_rows is None or before_rows is None:
        return None
    return after_rows - before_rows


def _xy_rows_new(before: dict, after: dict) -> int | None:
    before_rows = _as_int(before.get("rows"))
    after_rows = _as_int(after.get("rows"))
    if after_rows is None or before_rows is None:
        return None
    return after_rows - before_rows


def _closed_through(payload: Any) -> int | None:
    """星耀 /v1/sync/status → data.state.daily.detail.closed_through（yyyymmdd）。"""
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
    daily = ((data or {}).get("state") or {}).get("daily") if isinstance(data, Mapping) else None
    if not isinstance(daily, Mapping):
        return None
    detail = daily.get("detail") if isinstance(daily.get("detail"), Mapping) else {}
    return _as_int(detail.get("closed_through") if detail else None)


# ─── 默认执行器（测试用注入的假实现顶替） ─────────────────────────

def _default_runner(argv: list[str], timeout: float) -> Any:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def _default_http(method: str, url: str, timeout: float) -> Any:
    headers = {"Accept": "application/json"}
    token = os.environ.get("XINGYAO_API_TOKEN") or os.environ.get("XY_API_TOKEN") or ""
    if token and "8686" in url:
        headers["Authorization"] = f"Bearer {token.strip()}".strip()
    request = urllib.request.Request(url, method=method, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8", "replace")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise ValueError(f"响应不是 JSON: {exc}; 前 200 字: {body[:200]!r}") from exc


def _replace_file(src: Path, dst: Path) -> None:
    os.replace(src, dst)


# ─── record / 重试 ─────────────────────────────────────────────────

def _record(status: str, *, reason: str | None = None, error: str | None = None,
            rows_new: int | None = None, attempts: int = 0) -> dict:
    return {"status": status, "duration_seconds": 0.0, "rows_new": rows_new,
            "error": error, "reason": reason, "attempts": attempts}


def _backoff_sleep(ctx: "Ctx", attempt: int) -> None:
    if ctx.backoff > 0:
        ctx.sleep(ctx.backoff * (2 ** (attempt - 1)))


def _run_with_retry(ctx: "Ctx", argv: list[str], record: dict) -> Any:
    """跑子进程，失败/超时按 ctx.attempts 次退避重试；耗尽即 StepError。"""
    last: BaseException | None = None
    for attempt in range(1, ctx.attempts + 1):
        record["attempts"] += 1
        try:
            return ctx.runner(argv, ctx.subprocess_timeout)
        except subprocess.TimeoutExpired as exc:
            last = TimeoutError(f"timeout after {ctx.subprocess_timeout}s: {' '.join(argv)}（{exc}）")
        except Exception as exc:
            last = exc
            logger.warning("步骤命令失败（第 %s/%s 次）: %s", attempt, ctx.attempts, " ".join(argv))
        if attempt < ctx.attempts:
            _backoff_sleep(ctx, attempt)
    raise StepError(record, f"子进程失败: {last}")


def _http_with_retry(ctx: "Ctx", method: str, url: str, record: dict) -> Any:
    last: BaseException | None = None
    for attempt in range(1, ctx.attempts + 1):
        record["attempts"] += 1
        try:
            return ctx.http(method, url, ctx.http_timeout)
        except Exception as exc:
            last = exc
            logger.warning("HTTP %s 失败（第 %s/%s 次）: %s", method, attempt, ctx.attempts, url)
        if attempt < ctx.attempts:
            _backoff_sleep(ctx, attempt)
    raise StepError(record, f"HTTP {method} 失败: {last}")


# ─── 各步命令与前提 ────────────────────────────────────────────────

def _updater_command() -> str:
    return _env("QUANTGPT_STOCKDB_UPDATER").strip()


def _resolve_command(step_name: str, built_in: list[str]) -> tuple[list[str], dict]:
    """返回 (argv, checks)。env 覆盖命令时不做脚本存在性校验（命令由使用方保证）。"""
    override = _env(f"QUANTGPT_SYNC_CMD_{step_name.upper()}").strip()
    if override:
        return _split_command(override), {"command": override, "script": None, "script_exists": None}
    script = str(built_in[1])
    return list(built_in), {"command": list(built_in), "script": script,
                            "script_exists": Path(script).is_file()}


def _mirror_argv() -> list[str]:
    return [sys.executable, str(mirror_script()), "--incremental"]


def _xy_60m_argv(ctx: "Ctx") -> list[str]:
    return [sys.executable, str(xingyao_sync_script()), "daily-60m", "--date", ctx.date_compact]


def _prereqs(name: str, ctx: "Ctx") -> dict:
    """dry_run 的「前提校验」：只看配置/文件是否存在，绝不产生副作用、绝不打网络。"""
    if name == STEP_STOCKDB_UPDATER:
        command = _updater_command()
        return {"configured": bool(command), "command": command or None}
    if name == STEP_MIRROR:
        return _resolve_command(STEP_MIRROR, _mirror_argv())[1]
    if name == STEP_XINGYAO_DAILY:
        base_url = xingyao_base_url()
        return {"base_url": base_url or None, "configured": bool(base_url),
                "status_url": f"{base_url}/v1/sync/status" if base_url else None}
    if name == STEP_XINGYAO_60M:
        return _resolve_command(STEP_XINGYAO_60M, _xy_60m_argv(ctx))[1]
    base_url = self_base_url()
    return {"base_url": base_url or None, "configured": bool(base_url),
            "sample": ctx.sample,
            "compare_url": f"{base_url}/api/v1/data-health/compare?sample={ctx.sample}" if base_url else None}


# ─── 步骤实现 ──────────────────────────────────────────────────────

def _step_dry(name: str, ctx: "Ctx") -> dict:
    checks = _prereqs(name, ctx)
    problems: list[str] = []
    if checks.get("configured") is False:
        problems.append("命令/地址未配置")
    if checks.get("script_exists") is False:
        problems.append(f"脚本不存在: {checks.get('script')}")
    reason = f"dry_run：只校验前提，未执行「{STEP_TITLES[name]}」"
    if problems:
        reason += "（前提问题: " + "; ".join(problems) + "）"
    record = _record(STATUS_SKIPPED, reason=reason, attempts=0)
    record["checks"] = checks
    return record


def _step_stockdb_updater(ctx: "Ctx") -> dict:
    record = _record(STATUS_SKIPPED)
    command = _updater_command()
    if not command:
        record["reason"] = "可选步骤未启用：未配置 QUANTGPT_STOCKDB_UPDATER"
        return record
    argv = _split_command(command)
    result = _run_with_retry(ctx, argv, record)
    record["command"] = argv
    record["returncode"] = _as_int(getattr(result, "returncode", 0))
    record["status"] = STATUS_OK
    record["reason"] = f"上游同步命令执行完成（returncode={record['returncode']}）"
    return record


def _step_mirror(ctx: "Ctx") -> dict:
    record = _record(STATUS_SKIPPED)
    argv, checks = _resolve_command(STEP_MIRROR, _mirror_argv())
    if checks.get("script_exists") is False:
        record["reason"] = f"镜像构建脚本不存在: {checks.get('script')}"
        return record
    before = _read_json(_mirror_meta_path())
    result = _run_with_retry(ctx, argv, record)
    record["command"] = argv
    record["returncode"] = _as_int(getattr(result, "returncode", 0))
    record["rows_new"] = _mirror_rows_new(before, _read_json(_mirror_meta_path()))
    if record["returncode"] not in (0, None):
        raise StepError(record, f"build_mirror 返回码 {record['returncode']}: "
                                f"{str(getattr(result, 'stderr', ''))[-400:]}")
    record["status"] = STATUS_OK
    record["reason"] = "镜像增量构建完成"
    return record


def _step_xingyao_daily(ctx: "Ctx") -> dict:
    record = _record(STATUS_SKIPPED)
    base_url = xingyao_base_url()
    if not base_url:
        record["reason"] = "未配置 XINGYAO_BASE_URL（星耀服务地址）"
        return record
    status_url = f"{base_url}/v1/sync/status"
    payload = _http_with_retry(ctx, "GET", status_url, record)
    closed = _closed_through(payload)
    if closed is None:
        raise StepError(record, "星耀 /v1/sync/status 响应缺少 closed_through 字段")
    triggered = False
    if closed < ctx.date_int:
        _http_with_retry(ctx, "POST", f"{base_url}/v1/sync/run?job=daily", record)
        triggered = True
        payload = _http_with_retry(ctx, "GET", status_url, record)
        closed = _closed_through(payload)
        if closed is None:
            raise StepError(record, "触发补跑后复查：星耀响应缺少 closed_through 字段")
    record["closed_through"] = closed
    record["triggered"] = triggered
    if closed < ctx.date_int:
        raise StepError(record, f"星耀 daily 未覆盖 {ctx.date_compact}（closed_through={closed}），"
                                f"已触发一次 /v1/sync/run?job=daily 仍未追平")
    record["status"] = STATUS_OK
    record["reason"] = f"星耀 daily 已覆盖 {ctx.date_compact}（closed_through={closed}）" + \
                       ("（触发一次补跑后追平）" if triggered else "")
    return record


def _step_xingyao_60m(ctx: "Ctx") -> dict:
    record = _record(STATUS_SKIPPED)
    argv, checks = _resolve_command(STEP_XINGYAO_60M, _xy_60m_argv(ctx))
    if checks.get("script_exists") is False:
        record["reason"] = f"星耀同步脚本不存在: {checks.get('script')}"
        return record
    before = _read_xy_meta()
    result = _run_with_retry(ctx, argv, record)
    record["command"] = argv
    record["returncode"] = _as_int(getattr(result, "returncode", 0))
    record["rows_new"] = _xy_rows_new(before, _read_xy_meta())
    if record["returncode"] not in (0, None):
        raise StepError(record, f"xingyao_sync 返回码 {record['returncode']}: "
                                f"{str(getattr(result, 'stderr', ''))[-400:]}")
    record["status"] = STATUS_OK
    record["reason"] = "星耀 60 分钟线当日增量完成"
    return record


def _step_reconcile(ctx: "Ctx") -> dict:
    record = _record(STATUS_SKIPPED)
    base_url = self_base_url()
    if not base_url:
        record["reason"] = "未配置 QUANTGPT_API_BASE_URL（本服务地址）"
        return record
    url = f"{base_url}/api/v1/data-health/compare?sample={ctx.sample}"
    body = _http_with_retry(ctx, "GET", url, record)
    if not isinstance(body, Mapping):
        raise StepError(record, "对账响应不是 JSON 对象")
    record["summary"] = {
        "date": _as_int(body.get("date")),
        "sample": ctx.sample,
        "codes_requested": _as_int(body.get("codes_requested")),
        "sample_codes": _as_int(body.get("sample_codes")),
        "rows_compared": _as_int(body.get("rows_compared")),
        "flagged_over_1pct": _as_int(body.get("flagged_over_1pct")),
        "close": body.get("close"), "volume": body.get("volume"), "amount": body.get("amount"),
    }
    if not body.get("available"):
        raise StepError(record, f"对账不可用: {body.get('reason') or '响应未给 reason'}")
    record["status"] = STATUS_OK
    record["reason"] = f"对账快照已落状态（样本 {record['summary']['rows_compared']} 行）"
    return record


STEP_FUNCS: dict[str, Callable[["Ctx"], dict]] = {
    STEP_STOCKDB_UPDATER: _step_stockdb_updater,
    STEP_MIRROR: _step_mirror,
    STEP_XINGYAO_DAILY: _step_xingyao_daily,
    STEP_XINGYAO_60M: _step_xingyao_60m,
    STEP_RECONCILE: _step_reconcile,
}


# ─── 编排 ──────────────────────────────────────────────────────────

class Ctx:
    """一次编排的运行参数（测试用注入的 runner/http/sleep 顶替真实副作用）。"""

    def __init__(self, *, date_int: int, dry_run: bool, runner: Callable[..., Any],
                 http: Callable[..., Any], sleep: Callable[[float], None]) -> None:
        self.date_int = date_int
        self.date_compact = str(date_int)
        self.dry_run = dry_run
        self.runner = runner
        self.http = http
        self.sleep = sleep
        self.attempts = max(1, int(_env_number("QUANTGPT_SYNC_RETRIES", DEFAULT_ATTEMPTS)))
        self.subprocess_timeout = _env_number("QUANTGPT_SYNC_TIMEOUT", DEFAULT_SUBPROCESS_TIMEOUT)
        self.http_timeout = _env_number("QUANTGPT_SYNC_HTTP_TIMEOUT", DEFAULT_HTTP_TIMEOUT)
        self.backoff = _env_number("QUANTGPT_SYNC_BACKOFF", DEFAULT_BACKOFF)
        self.sample = max(1, int(_env_number("QUANTGPT_SYNC_SAMPLE", DEFAULT_SAMPLE)))


def _run_step(name: str, ctx: Ctx) -> dict:
    """单步隔离：任何异常都只影响这一步的 record。"""
    started = time.monotonic()
    try:
        if not step_enabled(name):
            record = _record(STATUS_SKIPPED, reason=f"已按 {step_switch(name)} 关闭该步")
        elif ctx.dry_run:
            record = _step_dry(name, ctx)
        else:
            record = STEP_FUNCS[name](ctx)
    except StepError as exc:
        record = exc.record or _record(STATUS_SKIPPED)
        record["status"] = STATUS_FAILED
        record["error"] = exc.message
        if not record.get("reason"):
            record["reason"] = exc.message
        logger.error("同步步骤 %s 失败: %s", name, exc.message)
    except Exception as exc:  # 兜底：未预期异常同样不得打断后续步骤
        record = _record(STATUS_FAILED, error=f"{type(exc).__name__}: {exc}",
                         reason=f"编排内部异常: {STEP_TITLES[name]}")
        logger.exception("同步步骤 %s 内部异常", name)
    record["duration_seconds"] = round(time.monotonic() - started, 3)
    record.setdefault("title", STEP_TITLES[name])
    return record


def _atomic_write_json(path: Path, payload: dict) -> None:
    """临时文件 + os.replace：读者永远看到完整 JSON，半写状态不会出现。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_file(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def write_state(payload: dict) -> tuple[bool, str | None]:
    """写状态文件；失败时旧文件保持原样（不丢），返回 (是否写入, 错误)。"""
    path = state_file()
    try:
        _atomic_write_json(path, payload)
        return True, None
    except Exception as exc:
        logger.error("写 %s 失败（旧状态保留）: %s", path, exc)
        return False, f"写 {path} 失败: {exc}"


def run_sync(date: Any = None, dry_run: Any = None, *, runner: Callable[..., Any] | None = None,
             http: Callable[..., Any] | None = None,
             sleep: Callable[[float], None] | None = None) -> dict:
    """按序跑完 5 步并写 `data/state/sync_status.json`，返回写盘的完整状态。

    可独立调用（cron/手动补跑/测试都用这个入口）；`runner`/`http`/`sleep` 仅供测试注入，
    不传即用真实的 subprocess.run / urllib / time.sleep。
    """
    date_int = normalize_date(date if date is not None else _env("QUANTGPT_SYNC_DATE") or None)
    dry = dry_run_requested() if dry_run is None else bool(dry_run)
    ctx = Ctx(date_int=date_int, dry_run=dry,
              runner=runner or _default_runner,
              http=http or _default_http,
              sleep=sleep or time.sleep)

    started_at = datetime.now()
    clock = time.monotonic()
    steps: dict[str, dict] = {}
    for name in STEP_ORDER:
        steps[name] = _run_step(name, ctx)

    failed = [name for name in STEP_ORDER if steps[name]["status"] == STATUS_FAILED]
    payload: dict[str, Any] = {
        "version": PAYLOAD_VERSION,
        "schedule": SCHEDULE,
        "date": ctx.date_int,
        "started_at": started_at.isoformat(timespec="seconds"),
        "ran_at": datetime.now().isoformat(timespec="seconds"),
        "duration_seconds": round(time.monotonic() - clock, 3),
        "dry_run": ctx.dry_run,
        "steps": steps,
        "failed_steps": failed,
        "ok": not failed,
    }
    written, write_error = write_state(payload)
    logger.info("18:00 同步编排结束 date=%s dry_run=%s ok=%s failed=%s",
                ctx.date_int, ctx.dry_run, payload["ok"], failed)
    return {**payload, "state_written": written, "state_path": str(state_file()),
            "state_error": write_error}
