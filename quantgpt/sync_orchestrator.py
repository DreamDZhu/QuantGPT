"""每日 18:00 三源增量同步编排（T7）。

编排顺序（每一步独立 try/except、独立超时与重试，失败不阻断后续）::

    1. stockdb_updater     [可选] 上游数据更新（env `QUANTGPT_STOCKDB_UPDATER` 指定的命令；未配置即 skipped）
    2. mirror              `build_mirror.py --incremental`（stockdb → 本地 parquet 镜像）
    3. xingyao_daily       星耀 daily 覆盖校验（T20 口径）：以 `GET /v1/sync/status` 的**实时**
                           `data.settle.closed_through`（时钟口径：18:00 及以后=当天）为准，
                           `data.state.daily.detail.closed_through` 仅兜底（record 标 source="stored"）；
                           落后则 `POST /v1/sync/run?job=daily` **恰好一次**（不重试；busy=true 视为
                           外部日更在跑）→ 之后按 `QUANTGPT_SYNC_POLL_INTERVAL` 轮询等待追平，
                           总预算 `QUANTGPT_SYNC_TRIGGER_BUDGET`；仍不覆盖即 failed。
                           record 带 `verdict`：clock_covered / data_covered / failed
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
    QUANTGPT_SYNC_POLL_INTERVAL      第 3 步触发后的轮询间隔秒（默认 30）
    QUANTGPT_SYNC_TRIGGER_BUDGET     第 3 步轮询总预算秒（默认 1800；用户确认值）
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
from datetime import datetime, timedelta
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
DEFAULT_POLL_INTERVAL = 30.0        # T20-D2：触发补跑后的复查间隔
DEFAULT_TRIGGER_BUDGET = 1800.0    # T20-D2：轮询总预算（用户确认 ③）

#: xingyao_daily 的判定结论（写入 record["verdict"]，供健康页区分口径）。
VERDICT_CLOCK_COVERED = "clock_covered"    # 实时 settle 时钟口径已覆盖
VERDICT_DATA_COVERED = "data_covered"      # 存储态数据已覆盖（兜底口径）
VERDICT_FAILED = "failed"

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
    """存储态口径：星耀 /v1/sync/status → data.state.daily.detail.closed_through（yyyymmdd）。

    注意：这是**上一轮日更跑完时写下的值**（星耀 18:00 日更要 ~19 分钟才更新它），
    不能用来判定「此刻是否已收盘可落库」。仅作 live_closed_through 的兜底。
    """
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
    daily = ((data or {}).get("state") or {}).get("daily") if isinstance(data, Mapping) else None
    if not isinstance(daily, Mapping):
        return None
    detail = daily.get("detail") if isinstance(daily.get("detail"), Mapping) else {}
    return _as_int(detail.get("closed_through") if detail else None)


def live_closed_through(payload: Any) -> tuple[int | None, str | None]:
    """覆盖判定的取值口径（T20-D1）：实时优先，存储态仅兜底。

    优先：``data.settle.closed_through`` —— 星耀 settle_info() 的**实时时钟口径**
    （periods.closed_through(now, settle_hour)：18:00 前=昨天，18:00 及以后=当天；
    与星耀内部「只写已收盘」口径一致，周末同样成立）。
    兜底：``data.state.daily.detail.closed_through`` —— 存储态；仅当 settle 缺失/非法时使用，
    调用方必须在 record 里标注 source="stored"，让健康页能区分两种口径。
    """
    if not isinstance(payload, Mapping):
        return None, None
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
    if isinstance(data, Mapping):
        settle = data.get("settle")
        if isinstance(settle, Mapping):
            value = _as_int(settle.get("closed_through"))
            if value is not None:
                return value, "settle"
    value = _closed_through(payload)
    return (value, "stored") if value is not None else (None, None)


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


def _http_once(ctx: "Ctx", method: str, url: str, record: dict) -> Any:
    """只发一次、绝不重试的 HTTP（T20-D2）。

    POST /v1/sync/run 会真的启动一次日更（单次实测 ~1118s），重试一次就是多触发一次；
    网络异常同样不重试 —— 触发语义必须幂等。校验响应体的职责在调用方。
    """
    record["attempts"] += 1
    try:
        return ctx.http(method, url, ctx.http_timeout)
    except Exception as exc:
        logger.warning("HTTP %s 失败（触发类请求不重试）: %s", method, url)
        raise StepError(record, f"HTTP {method} 失败: {exc}") from exc


def _wait_until_covered(ctx: "Ctx", record: dict, status_url: str) -> tuple[int, str]:
    """触发补跑后轮询等待追平（T20-D2）。

    - 每 `ctx.poll_interval` 秒 GET 一次 /v1/sync/status（GET 允许网络层重试）；
    - 总等待预算 `ctx.trigger_budget` 秒，耗尽即 StepError（错误含预算与最后 closed_through）；
    - 轮询期间响应 busy / running=true 只说明「外部日更正在跑」→ 继续等，不判失败
      （星耀自己的 18:00 任务持锁时，我们的 POST 会被 busy 挡下，数据照常写库）。
    """
    interval = max(1.0, ctx.poll_interval)
    budget = max(0.0, ctx.trigger_budget)
    spent = 0.0
    polls = 0
    last_closed: int | None = None
    last_source: str | None = None
    while True:
        polls += 1
        payload = _http_with_retry(ctx, "GET", status_url, record)
        closed, source = live_closed_through(payload)
        record["polls"] = polls
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if isinstance(data, Mapping) and (data.get("running") or data.get("busy")):
            record["external_busy"] = True
        if closed is not None:
            last_closed, last_source = closed, source
            record["closed_through"] = closed
            record["closed_through_source"] = source
            if closed >= ctx.date_int:
                return closed, source or "settle"
        if spent >= budget:
            raise StepError(record,
                            f"轮询预算 {budget:.0f}s 用尽（间隔 {interval:.0f}s，共轮询 {polls} 次）："
                            f"星耀 daily 未覆盖 {ctx.date_compact}，最后 closed_through={last_closed}"
                            + ("（外部任务持续 busy）" if record.get("external_busy") else ""))
        ctx.sleep(interval)
        spent += interval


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
        record["stderr_tail"] = str(getattr(result, "stderr", ""))[-400:]  # T20-D3：失败原因进 record
        raise StepError(record, f"build_mirror 返回码 {record['returncode']}: "
                                f"{record['stderr_tail']}")
    record["status"] = STATUS_OK
    record["reason"] = "镜像增量构建完成"
    return record


def _step_xingyao_daily(ctx: "Ctx") -> dict:
    """星耀 daily 覆盖校验（T20）：实时 settle 口径 → 不覆盖才触发一次 → 轮询等待 → verdict。"""
    record = _record(STATUS_SKIPPED)
    base_url = xingyao_base_url()
    if not base_url:
        record["reason"] = "未配置 XINGYAO_BASE_URL（星耀服务地址）"
        return record
    status_url = f"{base_url}/v1/sync/status"
    payload = _http_with_retry(ctx, "GET", status_url, record)
    closed, source = live_closed_through(payload)
    if closed is None:
        record["verdict"] = VERDICT_FAILED
        raise StepError(record, "星耀 /v1/sync/status 响应缺少 closed_through 字段"
                                "（实时 data.settle 与存储态 state.daily.detail 均无可用值）")
    record["closed_through"] = closed
    record["closed_through_source"] = source

    if closed >= ctx.date_int:
        record["verdict"] = VERDICT_CLOCK_COVERED if source == "settle" else VERDICT_DATA_COVERED
        record["status"] = STATUS_OK
        record["reason"] = (f"星耀 daily 已覆盖 {ctx.date_compact}（closed_through={closed}，"
                            f"来源：{'实时 settle 时钟口径' if source == 'settle' else '存储态兜底 source=stored'}）")
        return record

    # 未覆盖 → 恰好一次 POST（_http_once，不重试），再轮询等待追平
    resp = _http_once(ctx, "POST", f"{base_url}/v1/sync/run?job=daily", record)
    record["triggered"] = True
    if isinstance(resp, Mapping) and resp.get("ok") is False:
        if resp.get("busy"):
            # 外部（星耀自己的 18:00 日更）持锁在跑：不视为失败，轮询等待它把数据写齐
            record["triggered_busy"] = True
            record["external_busy"] = True
            logger.info("星耀 daily 触发被 busy 挡下（外部日更在跑），转入轮询等待")
        else:
            err_obj = resp.get("error") if isinstance(resp, Mapping) else None
            code = err_obj.get("code") if isinstance(err_obj, Mapping) else ""
            message = str(err_obj if err_obj is not None else resp)[:200]
            record["verdict"] = VERDICT_FAILED
            raise StepError(record, f"触发星耀 daily 补跑被拒（ok=false 且非 busy）: {code or ''} {message}".strip())
    closed, source = _wait_until_covered(ctx, record, status_url)
    record["verdict"] = VERDICT_CLOCK_COVERED if source == "settle" else VERDICT_DATA_COVERED
    record["status"] = STATUS_OK
    record["reason"] = (f"星耀 daily 已覆盖 {ctx.date_compact}（closed_through={closed}，"
                        f"来源：{'实时 settle 时钟口径' if source == 'settle' else '存储态兜底 source=stored'}，"
                        f"轮询 {record.get('polls', 0)} 次后追平"
                        + ("，触发时被 busy 挡下（外部日更在跑）" if record.get("triggered_busy") else "") + "）")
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
        record["stderr_tail"] = str(getattr(result, "stderr", ""))[-400:]  # T20-D3：失败原因进 record
        legend = {2: "2=分块失败(chunk_errors)", 3: "3=交易日但当日 0 行"}.get(record["returncode"], "")
        raise StepError(record, f"xingyao_sync 返回码 {record['returncode']}"
                                + (f"（{legend}）" if legend else "") + f": {record['stderr_tail']}")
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
        self.poll_interval = _env_number("QUANTGPT_SYNC_POLL_INTERVAL", DEFAULT_POLL_INTERVAL)
        self.trigger_budget = _env_number("QUANTGPT_SYNC_TRIGGER_BUDGET", DEFAULT_TRIGGER_BUDGET)


def _run_step(name: str, ctx: Ctx) -> dict:
    """单步隔离：任何异常都只影响这一步的 record。"""
    started = time.monotonic()
    checked_at = datetime.now().isoformat(timespec="seconds")  # T20：每步记「何时校验的」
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
        if name == STEP_XINGYAO_DAILY:
            record.setdefault("verdict", VERDICT_FAILED)   # 失败必须显式落 verdict（D1/D2）
        record["error"] = exc.message
        if not record.get("reason"):
            record["reason"] = exc.message
        logger.error("同步步骤 %s 失败: %s", name, exc.message)
    except Exception as exc:  # 兜底：未预期异常同样不得打断后续步骤
        record = _record(STATUS_FAILED, error=f"{type(exc).__name__}: {exc}",
                         reason=f"编排内部异常: {STEP_TITLES[name]}")
        logger.exception("同步步骤 %s 内部异常", name)
    record["duration_seconds"] = round(time.monotonic() - started, 3)
    record["checked_at"] = checked_at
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


def _recent_weekday(date_int: int) -> int:
    """date_int 当天或之前最近的「工作日」（周一~周五）。"""
    d = datetime.strptime(str(date_int), "%Y%m%d")
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return int(d.strftime("%Y%m%d"))


def _count_weekdays_after(after_int: int, upto_int: int) -> int:
    """(after, upto] 内的工作日个数。"""
    if after_int >= upto_int:
        return 0
    d = datetime.strptime(str(after_int), "%Y%m%d") + timedelta(days=1)
    end = datetime.strptime(str(upto_int), "%Y%m%d")
    n = 0
    while d <= end:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def data_covered_days(date_int: int) -> dict:
    """观测项（T20）：镜像日线库的 max(last) vs 最近交易日 → 缺口天数。

    交易日历本地不存在（`data/state` 无日历源），用**工作日近似**（weekday_approx）：
    只作观测与健康页展示，不参与任何步骤的成败判定；法定节假日可能被多计 1 天缺口。
    """
    meta = _meta_payload(_read_json(_mirror_meta_path()))
    codes_meta = meta.get("codes")
    lasts = []
    if isinstance(codes_meta, Mapping):
        for entry in codes_meta.values():
            if isinstance(entry, Mapping):
                day = _as_int(entry.get("last"))
                if day is not None:
                    lasts.append(day)
    if not lasts:
        return {"available": False, "calendar": "weekday_approx", "mirror_latest": None,
                "latest_trading_day": None, "missing_trading_days": None,
                "reason": "镜像 meta.json 不可读或没有可用的 codes[*].last"}
    latest = max(lasts)
    trading_day = _recent_weekday(date_int)
    return {"available": True, "calendar": "weekday_approx",
            "mirror_latest": latest, "latest_trading_day": trading_day,
            "missing_trading_days": _count_weekdays_after(latest, trading_day)}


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
        "data_covered_days": data_covered_days(ctx.date_int),  # T20 观测：日线库覆盖缺口
    }
    written, write_error = write_state(payload)
    logger.info("18:00 同步编排结束 date=%s dry_run=%s ok=%s failed=%s",
                ctx.date_int, ctx.dry_run, payload["ok"], failed)
    return {**payload, "state_written": written, "state_path": str(state_file()),
            "state_error": write_error}
