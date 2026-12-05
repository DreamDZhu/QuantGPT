"""星耀数据服务（xingyao-svc）HTTP 客户端 —— 只用标准库，零第三方依赖。

设计要点（对齐 `xingyao-api` 技能手册）：

1. **只走 HTTP**：绝不 `import AmazingData`、绝不自己 `login()`（同账号第二个会话会让
   正在运行的星耀服务静默退出）。
2. **错误必须显式**：信封 `{"ok": false, "error": {"code", "message"}}` 一律抛
   :class:`XingYaoError`，绝不把 error 当成功返回；服务端原样透出的参数错误
   （例如分钟线区间 > 366 自然日）保持 code/message 不变。
3. **重试有边界**：429 / `UPSTREAM_BUSY` 指数退避 2s → 4s → 8s（最多 ``max_retries`` 次）；
   5xx 只重试一次；4xx 参数/鉴权错误**不重试**（重试一百次也没用）。
4. **鉴权**：业务接口只认 ``Authorization: Bearer <token>``；本机默认无令牌时不带该头。

用法::

    from quantgpt.xingyao_client import XingYao

    xy = XingYao("http://localhost:8686")                      # 需要令牌时 token="..."
    rows = xy.kline(["600519"], "day", "20260101", source="db")
    fin = xy.query("balance_sheet", {"code_list": ["600519"]})   # 别传 begin_date！
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping, Sequence

__all__ = ["XingYao", "XingYaoError", "DAILY_PERIODS", "MINUTE_PERIODS", "VALID_PERIODS"]

DEFAULT_BASE_URL = "http://localhost:8686"

#: 本地库（source=db）支持的周期。
DAILY_PERIODS: tuple[str, ...] = ("day", "week", "month", "season", "year")
#: 分钟线只能 source=sdk，单次区间 ≤366 个自然日。
MINUTE_PERIODS: tuple[str, ...] = ("min1", "min3", "min5", "min10", "min15", "min30", "min60", "min120")
VALID_PERIODS: tuple[str, ...] = DAILY_PERIODS + MINUTE_PERIODS
VALID_SOURCES: tuple[str, ...] = ("db", "sdk")

_BUSY_STATUS: frozenset[int] = frozenset({429})
_BUSY_CODES: frozenset[str] = frozenset({"UPSTREAM_BUSY"})
_MAX_RETRIES = 3
_MAX_SERVER_ERROR_RETRIES = 1
_BACKOFF_BASE_SECONDS = 2.0


class XingYaoError(RuntimeError):
    """星耀服务返回 `ok:false`、HTTP 非 2xx，或网络不可达。

    `code` / `message` 保持服务端原值，便于把「366 自然日超限」这类业务错误
    原样反馈给上层（不要吞掉、也不要改写）。
    """

    def __init__(self, code: str, message: str, status: int = 0, body: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.status = status
        self.body = body


class XingYao:
    """星耀数据服务的最小同步客户端。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        token: str | None = None,
        timeout: float = 65,
        *,
        max_retries: int = _MAX_RETRIES,
        backoff_base: float = _BACKOFF_BASE_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = (token or "").strip()
        self.timeout = float(timeout)
        self.max_retries = int(max_retries)
        self.backoff_base = float(backoff_base)
        self._sleep = sleep

    # ------------------------------------------------------------- 通用请求

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """GET 业务接口，返回解包后的 `data`。"""
        return self._request("GET", path, params=params)

    def post(self, path: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """POST 业务接口（JSON body），返回解包后的 `data`。"""
        return self._request("POST", path, payload=dict(payload or {}))

    def healthz(self) -> dict[str, Any]:
        """在线状态。`/healthz` 是**扁平结构**，不套 `{ok,data}` 信封。"""
        return self._request("GET", "/healthz", unwrap=False)

    # ------------------------------------------------------------- 行情

    def kline(
        self,
        codes: Sequence[str],
        period: str,
        start: str | None = None,
        end: str | None = None,
        source: str = "db",
        *,
        begin_time: int | None = None,
        end_time: int | None = None,
    ) -> dict[str, Any]:
        """K 线。返回 `{rows, n, source, start, end, missing, truncated}`。

        `source="db"` 读本地库（仅 :data:`DAILY_PERIODS`，毫秒级）；`source="sdk"` 走上游。
        **分钟线（min1~min120）只能 `source="sdk"`**，且单次区间 ≤366 个自然日
        （超限由服务端返回 400 `BAD_REQUEST`，本客户端原样抛出）。

        注意：返回里的 `date` 是**周期 / bar 起点**，不是期末。
        """
        code_list = [str(code) for code in codes]
        if not code_list:
            raise ValueError("kline: codes 不能为空")
        if period not in VALID_PERIODS:
            raise ValueError(f"kline: 未知 period={period!r}，可用 {list(VALID_PERIODS)}")
        if source not in VALID_SOURCES:
            raise ValueError(f"kline: 未知 source={source!r}，可用 {list(VALID_SOURCES)}")
        if period in MINUTE_PERIODS and source != "sdk":
            raise ValueError(
                f"kline: 分钟线 period={period!r} 只支持 source='sdk'（source='db' 会被服务端拒绝 400）"
            )

        payload: dict[str, Any] = {"codes": code_list, "period": period, "source": source}
        if start is not None:
            payload["start"] = start
        if end is not None:
            payload["end"] = end
        if begin_time is not None:
            payload["begin_time"] = begin_time
        if end_time is not None:
            payload["end_time"] = end_time
        return self.post("/v1/kline", payload)

    def quote(self, codes: Sequence[str], **params: Any) -> dict[str, Any]:
        """最新快照（服务端 10 秒 TTL）。"""
        merged: dict[str, Any] = {"codes": ",".join(str(c) for c in codes), **params}
        return self.get("/v1/quote", merged)

    # ------------------------------------------------------------- 查询与元数据

    def query(self, table: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """通用表查询（57 张表：财务/股东/分红/可转债…）。表名与必填参数先看 :meth:`tables`。

        ⚠️ 不要传 `begin_date`：服务端会重写整个本地 H5 文件（170 GB 级，极慢且占锁）。
        """
        if not table:
            raise ValueError("query: table 不能为空")
        return self.post("/v1/query", {"table": table, "params": dict(params or {})})

    def tables(self) -> dict[str, Any]:
        """列出 57 张查询表及每张表的必填参数。"""
        return self.get("/v1/tables")

    def code_list(self, security_type: str | None = None) -> dict[str, Any]:
        """证券代码表（约 5,580 只）。"""
        return self.get("/v1/code_list", {"security_type": security_type})

    def calendar(self, start: str | None = None, end: str | None = None, market: str | None = None) -> dict[str, Any]:
        """交易日历。"""
        return self.get("/v1/calendar", {"start": start, "end": end, "market": market})

    # ------------------------------------------------------------- 内部实现

    def _url(self, path: str, params: Mapping[str, Any] | None) -> str:
        url = path if path.startswith("http") else self.base_url + ("/" + path.lstrip("/"))
        query = {key: value for key, value in (params or {}).items() if value is not None}
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        return url

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        params: Mapping[str, Any] | None = None,
        unwrap: bool = True,
    ) -> Any:
        url = self._url(path, params)
        data: bytes | None = None if payload is None else json.dumps(dict(payload)).encode("utf-8")

        busy_retries = 0
        server_error_retries = 0
        while True:
            status, body = self._once(method, url, data)

            if unwrap:
                if body.get("ok") is True:
                    return body.get("data")
            elif 200 <= status < 300:
                return body

            error = body.get("error") or {}
            err = XingYaoError(
                str(error.get("code", "UNKNOWN")),
                str(error.get("message", "")),
                status,
                body,
            )

            if status in _BUSY_STATUS or err.code in _BUSY_CODES:
                if busy_retries < self.max_retries:
                    self._sleep(self.backoff_base * (2**busy_retries))  # 2s → 4s → 8s
                    busy_retries += 1
                    continue
                raise err

            if 500 <= status < 600:
                if server_error_retries < _MAX_SERVER_ERROR_RETRIES:
                    self._sleep(self.backoff_base)
                    server_error_retries += 1
                    continue
                raise err

            raise err  # 4xx：参数/鉴权错误不重试

    def _once(self, method: str, url: str, data: bytes | None) -> tuple[int, dict[str, Any]]:
        """发一次 HTTP 请求，返回 `(status, parsed_json)`。网络错误直接抛，不重试。"""
        request = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = int(getattr(response, "status", 200) or 200)
                raw: bytes = response.read()
        except urllib.error.HTTPError as exc:  # 4xx/5xx：先读错误体，再决定要不要重试
            status = int(exc.code)
            raw = _read_error_body(exc)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise XingYaoError("NETWORK", f"{type(exc).__name__}: {exc}") from exc

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = {
                "ok": False,
                "error": {
                    "code": "HTTP_ERROR",
                    "message": raw.decode("utf-8", "replace")[:200],
                },
            }
        if not isinstance(parsed, dict):
            parsed = {"ok": False, "error": {"code": "BAD_PAYLOAD", "message": str(parsed)[:200]}}
        return status, parsed


def _read_error_body(exc: urllib.error.HTTPError) -> bytes:
    try:
        raw = exc.read()
    except Exception:  # pragma: no cover - 极少数 fp 已关闭的情况
        return b""
    return raw if isinstance(raw, bytes) else str(raw).encode("utf-8", "replace")
