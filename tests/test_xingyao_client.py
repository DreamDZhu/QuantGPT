"""星耀 HTTP 客户端单测（假 HTTP，不触网）。

覆盖: 请求体构造 / Bearer 头 / GET query 串 / 429 指数退避(2,4,8) 次数 /
5xx 只重试一次 / 4xx 不重试 / ok:false 抛 XingYaoError / 分钟线+db 拒绝 /
366 自然日超限错误原样透出。

真实网络探针在文件末尾，标 @pytest.mark.integration，默认 skip
（XY_INTEGRATION=1 时才跑）。
"""
from __future__ import annotations

import io
import json
import os
import urllib.error
import urllib.request
from email import message as email_message
from typing import Any, Iterable
from unittest.mock import patch

import pytest

from quantgpt.xingyao_client import XingYao, XingYaoError

BASE = "http://localhost:8686"
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"


# ------------------------------------------------------------------ 假 HTTP


class FakeResponse:
    """最小可用的 urlopen 返回值（支持 with 语法 + .read() + .status）。"""

    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def http_error(status: int, code: str, message: str, url: str = f"{BASE}/v1/kline") -> urllib.error.HTTPError:
    body = json.dumps({"ok": False, "error": {"code": code, "message": message}}).encode("utf-8")
    return urllib.error.HTTPError(url, status, "Error", email_message.Message(), io.BytesIO(body))


def busy_error(status: int = 429, code: str = "UPSTREAM_BUSY", message: str = "上游限频") -> Any:
    """可重复调用的错误工厂：每次返回一个 body 未被消费的新 HTTPError。"""

    def _make() -> urllib.error.HTTPError:
        return http_error(status, code, message)

    return _make


def ok(payload: dict[str, Any]) -> FakeResponse:
    return FakeResponse({"ok": True, "data": payload})


class FakeSleep:
    """记录退避时长，避免测试真等 14 秒。"""

    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class FakeOpen:
    """按脚本依次返回响应 / 抛异常，并记录每个 Request。

    脚本条目既可以是现成对象，也可以是**工厂函数**（HTTPError 的 body 是一次性的流，
    重试时必须每次新建，否则第二次读到空 body）。
    """

    def __init__(self, script: Iterable[Any]) -> None:
        self.script = list(script)
        self.requests: list[urllib.request.Request] = []

    def __call__(self, req: urllib.request.Request, timeout: float | None = None) -> Any:
        self.requests.append(req)
        item = self.script[len(self.requests) - 1]
        if callable(item):
            item = item()
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def calls(self) -> int:
        return len(self.requests)


def make_client(
    script: Iterable[Any],
    *,
    token: str | None = None,
    max_retries: int = 3,
    timeout: float = 65,
) -> tuple[XingYao, FakeOpen, FakeSleep]:
    fake_open = FakeOpen(script)
    sleep = FakeSleep()
    client = XingYao(BASE, token=token, timeout=timeout, max_retries=max_retries, sleep=sleep)
    return client, fake_open, sleep


def body_of(req: urllib.request.Request) -> dict[str, Any]:
    data = req.data
    assert isinstance(data, (bytes, bytearray))
    return json.loads(bytes(data).decode("utf-8"))


def header_of(req: urllib.request.Request, name: str) -> str | None:
    lowered = {k.lower(): v for k, v in (req.header_items() or [])}
    return lowered.get(name.lower())


# ------------------------------------------------------------------ 请求构造


def test_kline_builds_post_body() -> None:
    client, fake_open, _ = make_client([ok({"n": 2, "rows": []})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        out = client.kline(["600519", "000001"], "day", "20260101", "20260131", source="db")

    assert out == {"n": 2, "rows": []}
    assert fake_open.calls == 1
    req = fake_open.requests[0]
    assert req.full_url == f"{BASE}/v1/kline"
    assert req.get_method() == "POST"
    assert body_of(req) == {
        "codes": ["600519", "000001"],
        "period": "day",
        "start": "20260101",
        "end": "20260131",
        "source": "db",
    }
    assert header_of(req, "Content-Type") == "application/json"


def test_kline_omits_missing_end_and_keeps_minute_window_params() -> None:
    client, fake_open, _ = make_client([ok({"n": 0})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        client.kline(["600519"], "min5", "20261204", source="sdk", begin_time=930, end_time=1130)

    body = body_of(fake_open.requests[0])
    assert "end" not in body
    assert body["source"] == "sdk"
    assert body["begin_time"] == 930
    assert body["end_time"] == 1130


def test_kline_rejects_minute_period_with_db_source() -> None:
    client, fake_open, _ = make_client([ok({"n": 0})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(ValueError, match="sdk"):
            client.kline(["600519"], "min5", "20261201", "20261204", source="db")
    assert fake_open.calls == 0


def test_kline_rejects_unknown_period_and_empty_codes() -> None:
    client, fake_open, _ = make_client([ok({"n": 0})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(ValueError, match="period"):
            client.kline(["600519"], "hour", "20261201", source="db")
        with pytest.raises(ValueError):
            client.kline([], "day", "20261201", source="db")
    assert fake_open.calls == 0


def test_query_builds_table_and_params_body() -> None:
    client, fake_open, _ = make_client([ok({"n": 734})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        out = client.query("income", {"code_list": ["600519"]})

    assert out == {"n": 734}
    req = fake_open.requests[0]
    assert req.full_url == f"{BASE}/v1/query"
    assert body_of(req) == {"table": "income", "params": {"code_list": ["600519"]}}


def test_get_calendar_encodes_query_params() -> None:
    client, fake_open, _ = make_client([ok({"days": []})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        client.calendar("20260101", "20260131")

    req = fake_open.requests[0]
    assert req.get_method() == "GET"
    assert req.full_url.startswith(f"{BASE}/v1/calendar?")
    assert "start=20260101" in req.full_url
    assert "end=20260131" in req.full_url


def test_code_list_hits_plain_path() -> None:
    client, fake_open, _ = make_client([ok({"codes": []})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        client.code_list()

    req = fake_open.requests[0]
    assert req.full_url == f"{BASE}/v1/code_list"
    assert req.data is None


# ------------------------------------------------------------------ 鉴权


def test_no_auth_header_without_token() -> None:
    client, fake_open, _ = make_client([ok({"n": 0})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        client.kline(["600519"], "day", "20260101", source="db")

    assert header_of(fake_open.requests[0], "Authorization") is None


def test_bearer_header_when_token_present() -> None:
    client, fake_open, _ = make_client([ok({"n": 0})], token="sekret")
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        client.kline(["600519"], "day", "20260101", source="db")

    assert header_of(fake_open.requests[0], "Authorization") == "Bearer sekret"


# ------------------------------------------------------------------ 退避重试


def test_429_retries_three_times_with_exponential_backoff() -> None:
    client, fake_open, sleep = make_client([busy_error()] * 3 + [ok({"n": 1})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        out = client.kline(["600519"], "day", "20260101", source="db")

    assert out == {"n": 1}
    assert fake_open.calls == 4
    assert sleep.calls == [2, 4, 8]


def test_429_exhausting_retries_raises_xingyao_error() -> None:
    client, fake_open, sleep = make_client([busy_error()] * 4)
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(XingYaoError) as exc:
            client.kline(["600519"], "day", "20260101", source="db")

    assert exc.value.code == "UPSTREAM_BUSY"
    assert exc.value.status == 429
    assert fake_open.calls == 4
    assert sleep.calls == [2, 4, 8]


def test_upstream_busy_in_200_body_is_also_retried() -> None:
    client, fake_open, sleep = make_client(
        [FakeResponse({"ok": False, "error": {"code": "UPSTREAM_BUSY", "message": "排队超时"}}), ok({"n": 1})]
    )
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        out = client.query("income", {"code_list": ["600519"]})

    assert out == {"n": 1}
    assert sleep.calls == [2]


def test_5xx_retries_only_once() -> None:
    client, fake_open, sleep = make_client([busy_error(500, "INTERNAL", "服务内部错"), ok({"n": 1})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        out = client.kline(["600519"], "day", "20260101", source="db")

    assert out == {"n": 1}
    assert fake_open.calls == 2
    assert sleep.calls == [2]


def test_5xx_second_failure_raises_without_more_retries() -> None:
    boom = busy_error(500, "INTERNAL", "服务内部错")
    client, fake_open, sleep = make_client([boom, boom, ok({"n": 1})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(XingYaoError) as exc:
            client.kline(["600519"], "day", "20260101", source="db")

    assert exc.value.code == "INTERNAL"
    assert fake_open.calls == 2
    assert sleep.calls == [2]


def test_4xx_never_retries() -> None:
    bad = http_error(400, "BAD_REQUEST", "未知表名")
    client, fake_open, sleep = make_client([bad])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(XingYaoError) as exc:
            client.query("nope", {"code_list": ["600519"]})

    assert exc.value.code == "BAD_REQUEST"
    assert fake_open.calls == 1
    assert sleep.calls == []


# ------------------------------------------------------------------ 错误信封


def test_ok_false_raises_xingyao_error_with_code_and_message() -> None:
    client, fake_open, _ = make_client([FakeResponse({"ok": False, "error": {"code": "NO_DATA", "message": "区间无数据"}}, status=404)])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(XingYaoError) as exc:
            client.calendar("20260101", "20260131")

    assert exc.value.code == "NO_DATA"
    assert exc.value.message == "区间无数据"
    assert str(exc.value) == "[NO_DATA] 区间无数据"


def test_366_day_limit_error_passes_through_unchanged() -> None:
    msg = "分钟线单次区间不得超过 366 个自然日"
    too_long = http_error(400, "BAD_REQUEST", msg)
    client, fake_open, sleep = make_client([too_long])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(XingYaoError) as exc:
            client.kline(["600519"], "min5", "20240101", "20251231", source="sdk")

    assert exc.value.code == "BAD_REQUEST"
    assert exc.value.message == msg
    assert "366" in exc.value.message
    assert fake_open.calls == 1
    assert sleep.calls == []


def test_non_json_error_body_becomes_http_error() -> None:
    def bad_gateway() -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            f"{BASE}/v1/kline", 502, "Bad Gateway", email_message.Message(), io.BytesIO(b"<html>oops</html>")
        )

    client, fake_open, sleep = make_client([bad_gateway, bad_gateway])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(XingYaoError) as exc:
            client.kline(["600519"], "day", "20260101", source="db")

    assert exc.value.code == "HTTP_ERROR"
    assert "oops" in exc.value.message
    assert fake_open.calls == 2


def test_network_failure_raises_network_error_without_retry() -> None:
    client, fake_open, sleep = make_client([urllib.error.URLError("connection refused")])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        with pytest.raises(XingYaoError) as exc:
            client.code_list()

    assert exc.value.code == "NETWORK"
    assert fake_open.calls == 1
    assert sleep.calls == []


def test_generic_post_and_get_helpers_work() -> None:
    client, fake_open, _ = make_client([ok({"ok": True}), ok({"tables": []})])
    with patch("quantgpt.xingyao_client.urllib.request.urlopen", side_effect=fake_open):
        client.post("/v1/sync/run?job=daily", {})
        client.get("/v1/tables", {"limit": 5})

    assert fake_open.requests[0].full_url == f"{BASE}/v1/sync/run?job=daily"
    assert body_of(fake_open.requests[0]) == {}
    assert fake_open.requests[1].full_url == f"{BASE}/v1/tables?limit=5"


# ------------------------------------------------------------------ 真实探针（默认 skip）


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_healthz_and_kline() -> None:
    live = XingYao(BASE)
    health = live.healthz()
    assert health.get("ok") is True

    data = live.kline(["600519"], "day", "20260101", source="db")
    assert data["n"] > 0
    assert data["rows"][0]["code"] == "600519"


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_minute_db_rejected_by_server() -> None:
    live = XingYao(BASE)
    with pytest.raises(XingYaoError):
        live.post("/v1/kline", {"codes": ["600519"], "period": "min5", "start": "20261204", "source": "db"})
