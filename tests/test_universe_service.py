"""T2 时点成分服务单测（假 HTTP / 合成成分表，不触网）。

覆盖: INDEX_CODES 映射 / refresh 落盘列与原子写 / truncated 与行数校验 /
members 历史时点语义（入、出、再入、INDATE 当日算入、OUTDATE 当日不算）/
date 解析（'YYYY-MM-DD' | 'YYYYMMDD' | None→今天）/ 代码归一 sh.|sz.|bj. /
缓存缺失或为空返回 None / market_data.get_universe 优先与回退。

真实探针在文件末尾，标 @pytest.mark.integration，默认 skip（XY_INTEGRATION=1 才跑）。
"""
from __future__ import annotations

import logging
import os
import re
from datetime import date, timedelta
from typing import Any, Iterable

import pandas as pd
import pytest

from quantgpt import market_data, universe_service
from quantgpt.universe_service import (
    INDEX_CODES,
    UniverseServiceError,
    cache_path,
    format_code,
    members,
    normalize_date,
    refresh,
)

logger = logging.getLogger(__name__)
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"
INDEX_CODE = "000300.SH"


# ------------------------------------------------------------------ 夹具


@pytest.fixture(autouse=True)
def xy_cache_dir(tmp_path, monkeypatch):
    """所有测试的星耀成分缓存重定向到 tmp_path，不碰 data/。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    return tmp_path


def row(con_code: str, indate: str | None, outdate: str | None,
        index_code: str = INDEX_CODE, index_name: str = "沪深300") -> dict[str, Any]:
    """星耀 index_constituent 的一行（与真实返回同构：CON_CODE 带交易所后缀）。"""
    return {
        "INDEX_CODE": index_code,
        "CON_CODE": con_code,
        "INDATE": indate,
        "OUTDATE": outdate,
        "INDEX_NAME": index_name,
        "code": index_code.split(".")[0],
        "date": 0,
    }


def payload(rows: Iterable[dict[str, Any]], *, n: int | None = None, truncated: bool = False) -> dict[str, Any]:
    rows = list(rows)
    return {
        "table": "index_constituent",
        "method": "info:get_index_constituent",
        "rows": rows,
        "n": len(rows) if n is None else n,
        "truncated": truncated,
        "codes_sent": [INDEX_CODE],
    }


class FakeXingYao:
    """假客户端：记录调用，返回预设信封内容。"""

    def __init__(self, payload: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def query(self, table: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((table, dict(params or {})))
        if self.error is not None:
            raise self.error
        return self.payload


TODAY = date.today()
TOMORROW = TODAY + timedelta(days=1)


def synthetic_rows() -> list[dict[str, Any]]:
    """入 / 出 / 再入 / 边界日 / 非 6 位码 的合成成分表。"""
    return [
        row("600000.SH", "20200101", None),                 # 一直在册
        row("600001.SH", "20200101", "20230601"),          # 2023-06-01 出（当日不算）
        row("000001.SZ", "20220110", "20240101"),          # 2022-01-10 入（当日算入）
        row("300750.SZ", "20200601", "20210101"),          # 第一段
        row("300750.SZ", "20240628", None),                # 再入（INDATE 当日算入）
        row("920002.BJ", "20210101", None),                # 北交所 → bj.
        row("T00018.SH", "20050408", "20061019"),          # 非 6 位数字码 → 丢弃
        row("600999.SH", TOMORROW.strftime("%Y%m%d"), None),  # 未来才入 → 今天不该出现
    ]


def seed_cache(name: str = "hs300", rows: list[dict[str, Any]] | None = None) -> int:
    fake = FakeXingYao(payload(synthetic_rows() if rows is None else rows))
    return refresh(name, client=fake)


def ms(name: str, date: Any = None) -> list[str]:
    """members() 的测试包装：明确断言缓存存在（None 与列表是两条不同的路径）。"""
    out = members(name, date)
    assert out is not None
    return out


# ------------------------------------------------------------------ INDEX_CODES


def test_index_codes_maps_the_verified_indexes_including_sz50() -> None:
    """T10: 股票池必须有 sz50（上证50）。"""
    assert INDEX_CODES == {
        "hs300": "000300.SH",
        "zz500": "000905.SH",
        "csi500": "000905.SH",
        "csi1000": "000852.SH",
        "sz50": "000016.SH",
    }
    assert "csi2000" not in INDEX_CODES  # 未验证，不纳入


def test_sz50_refresh_uses_000016_sh_and_caches_as_sz50(xy_cache_dir) -> None:
    fake = FakeXingYao(payload([
        row("600000.SH", "20040102", None, index_code="000016.SH", index_name="上证50"),
        row("000001.SZ", "20040102", "20100101", index_code="000016.SH", index_name="上证50"),
    ]))
    assert refresh("sz50", client=fake) == 2
    assert fake.calls == [("index_constituent", {"code_list": ["000016.SH"]})]
    assert cache_path("sz50") == xy_cache_dir / "sz50.parquet"
    assert cache_path("sz50").exists()

    out = ms("sz50", "2009-12-31")
    assert out == ["sh.600000", "sz.000001"]


def test_get_universe_sz50_goes_through_xingyao(monkeypatch) -> None:
    """sz50 必须走星耀 index_constituent，不回退旧链路（旧链路没有上证50 的可靠来源）。"""
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        universe_service, "members",
        lambda name, date=None: calls.append((name, date)) or [f"sh.60000{i}" for i in range(10)],
    )
    monkeypatch.setattr(
        market_data, "_fetch_index_constituents",
        lambda name, date=None: pytest.fail("sz50 命中星耀时不该回退旧链路"),
    )

    out = market_data.get_universe("sz50", "2024-06-28")
    assert len(out) == 10
    assert calls == [("sz50", "2024-06-28")]


def test_unknown_universe_message_lists_sz50(monkeypatch) -> None:
    with pytest.raises(ValueError, match="sz50"):
        market_data.get_universe("not-a-pool", "2024-06-28")


def test_refresh_uses_mapped_index_code_and_query_table(monkeypatch) -> None:
    fake = FakeXingYao(payload([row("600000.SH", "20200101", None, index_code="000905.SH",
                                    index_name="中证500")]))
    made: list[str] = []

    def factory(base_url: str = "http://localhost:8686", **kwargs: Any) -> FakeXingYao:
        made.append(base_url)
        return fake

    monkeypatch.setattr(universe_service, "XingYao", factory)
    monkeypatch.setenv("XINGYAO_BASE_URL", "http://127.0.0.1:9999")

    assert refresh("csi500") == 1
    assert made == ["http://127.0.0.1:9999"]
    assert fake.calls == [("index_constituent", {"code_list": ["000905.SH"]})]
    assert cache_path("csi500").exists()


def test_refresh_rejects_unsupported_index_name() -> None:
    fake = FakeXingYao(payload([]))
    with pytest.raises(UniverseServiceError, match="csi2000"):
        refresh("csi2000", client=fake)
    assert fake.calls == []  # 不认识的指数不发请求


def test_refresh_rejects_mismatched_index_code(xy_cache_dir) -> None:
    """实测: 星耀 index_constituent 对 000905.SH 也返回 000300.SH 成分 → 必须拒绝落盘。"""
    fake = FakeXingYao(payload([row("600000.SH", "20050408", None)]))  # INDEX_CODE=000300.SH
    with pytest.raises(UniverseServiceError, match="不匹配"):
        refresh("zz500", client=fake)
    assert not cache_path("zz500").exists()


# ------------------------------------------------------------------ refresh 落盘


def test_refresh_writes_expected_columns_and_int_dates(xy_cache_dir) -> None:
    assert seed_cache() == len(synthetic_rows()) - 1  # T00018.SH 被丢弃

    path = cache_path("hs300")
    assert path.exists() and path.parent == xy_cache_dir
    df = pd.read_parquet(path)
    assert list(df.columns) == ["stock6", "indate", "outdate", "index_name"]
    assert len(df) == 7
    assert set(df["stock6"]) == {"600000", "600001", "000001", "300750", "920002", "600999"}
    assert all(isinstance(s, str) and len(s) == 6 and s.isdigit() for s in df["stock6"])
    assert df.loc[df["stock6"] == "600000", "indate"].iloc[0] == 20200101
    assert df.loc[df["stock6"] == "T00018", "indate"].shape[0] == 0
    assert df.loc[df["stock6"] == "600001", "outdate"].iloc[0] == 20230601
    assert pd.isna(df.loc[df["stock6"] == "600000", "outdate"].iloc[0])
    assert set(df["index_name"]) == {"沪深300"}


def test_refresh_drops_rows_without_indate(xy_cache_dir) -> None:
    # 缺 INDATE 的行不可判定 → 丢弃；全部缺 INDATE → 视为空响应
    fake = FakeXingYao(payload([row("600000.SH", None, None), row("600001.SH", "20200101", None)]))
    assert refresh("hs300", client=fake) == 1
    assert list(pd.read_parquet(cache_path("hs300"))["stock6"]) == ["600001"]

    with pytest.raises(UniverseServiceError):
        refresh("csi500", client=FakeXingYao(payload([row("600000.SH", None, None), row("000001.SZ", "", None)])))
    assert not cache_path("csi500").exists()


def test_refresh_rejects_empty_response_without_writing_cache(xy_cache_dir) -> None:
    fake = FakeXingYao(payload([]))
    with pytest.raises(UniverseServiceError):
        refresh("hs300", client=fake)
    assert not cache_path("hs300").exists()


def test_refresh_rejects_truncated_response(xy_cache_dir) -> None:
    fake = FakeXingYao(payload(synthetic_rows(), truncated=True))
    with pytest.raises(UniverseServiceError, match="truncated"):
        refresh("hs300", client=fake)
    assert not cache_path("hs300").exists()


def test_refresh_rejects_row_count_mismatch(xy_cache_dir) -> None:
    fake = FakeXingYao(payload(synthetic_rows(), n=len(synthetic_rows()) + 5))
    with pytest.raises(UniverseServiceError, match="行数"):
        refresh("hs300", client=fake)
    assert not cache_path("hs300").exists()


def test_refresh_atomic_write_keeps_old_cache_and_leaves_no_temp_file(xy_cache_dir, monkeypatch) -> None:
    seed_cache(rows=[row("600000.SH", "20200101", None)])
    before = pd.read_parquet(cache_path("hs300"))

    def boom(df: pd.DataFrame, path) -> None:
        raise OSError("写盘失败")

    monkeypatch.setattr(universe_service, "_write_parquet_frame", boom)
    with pytest.raises(OSError, match="写盘失败"):
        refresh("hs300", client=FakeXingYao(payload(synthetic_rows())))

    after = pd.read_parquet(cache_path("hs300"))
    assert len(after) == len(before) == 1  # 旧缓存完好
    assert [p.name for p in xy_cache_dir.iterdir() if p.suffix == ".tmp"] == []
    assert [p.name for p in xy_cache_dir.iterdir()] == ["hs300.parquet"]


def test_refresh_overwrites_previous_cache() -> None:
    seed_cache(rows=[row("600000.SH", "20200101", None)])
    seed_cache(rows=[row("600000.SH", "20200101", None), row("000001.SZ", "20210101", None)])
    assert len(pd.read_parquet(cache_path("hs300"))) == 2


# ------------------------------------------------------------------ 日期解析


def test_normalize_date_accepts_both_formats() -> None:
    assert normalize_date("2024-06-28") == 20240628
    assert normalize_date("20240628") == 20240628
    assert normalize_date("2024-6-8") == 20240608
    assert normalize_date(date(2024, 6, 28)) == 20240628


def test_normalize_date_none_is_today() -> None:
    assert normalize_date(None) == int(TODAY.strftime("%Y%m%d"))


@pytest.mark.parametrize("bad", ["2024-13-99", "not-a-date", "2024/06/28x", ""])
def test_normalize_date_rejects_garbage(bad: str) -> None:
    with pytest.raises(ValueError):
        normalize_date(bad)


# ------------------------------------------------------------------ 代码归一


def test_format_code_maps_first_digit_to_exchange() -> None:
    assert format_code("600000") == "sh.600000"
    assert format_code("688981") == "sh.688981"
    assert format_code("000001") == "sz.000001"
    assert format_code("300750") == "sz.300750"
    assert format_code("920002") == "bj.920002"


@pytest.mark.parametrize("bad", ["123456", "T00018", "60000"])
def test_format_code_rejects_unknown_prefix(bad: str) -> None:
    with pytest.raises(ValueError):
        format_code(bad)


# ------------------------------------------------------------------ members 时点语义


def test_members_at_entry_date_counts_in_and_at_exit_date_does_not() -> None:
    seed_cache()

    # 2022-01-10 = 000001 的 INDATE：算入
    assert "sz.000001" in ms("hs300", "2022-01-10")
    # 2023-06-01 = 600001 的 OUTDATE：不算
    assert ms("hs300", "20230601") == ["bj.920002", "sh.600000", "sz.000001"]  # 排序、去重、无 600001
    # 2023-05-31 仍在册
    assert "sh.600001" in ms("hs300", "2023-05-31")


def test_members_handles_reentry_of_the_same_stock() -> None:
    seed_cache()
    assert "sz.300750" in ms("hs300", "2020-12-31")      # 第一段在册
    assert "sz.300750" not in ms("hs300", "2021-01-01")  # OUTDATE 当日
    assert "sz.300750" not in ms("hs300", "2024-06-27")  # 两段之间
    assert "sz.300750" in ms("hs300", "2024-06-28")      # 再入当日
    assert "sz.300750" in ms("hs300", "2025-01-01")      # 再入后仍在册


def test_members_both_date_formats_agree() -> None:
    seed_cache()
    assert ms("hs300", "2024-06-28") == ms("hs300", "20240628")


def test_members_without_date_defaults_to_today() -> None:
    seed_cache()
    out = ms("hs300")
    assert out
    assert "sh.600000" in out and "bj.920002" in out and "sz.300750" in out
    assert "sh.600001" not in out          # 已出
    assert "sz.000001" not in out          # 已出
    assert "sh.600999" not in out          # 未来才入
    assert all(re.fullmatch(r"(sh|sz|bj)\.\d{6}", c) for c in out)
    assert len(out) == len(set(out))


def test_members_rejects_unsupported_index_name() -> None:
    with pytest.raises(UniverseServiceError, match="csi2000"):
        members("csi2000", "2024-06-28")


def test_members_returns_none_when_cache_file_is_missing(xy_cache_dir) -> None:
    assert members("hs300", "2024-06-28") is None


def test_members_returns_none_when_cache_file_is_empty(xy_cache_dir) -> None:
    xy_cache_dir.mkdir(parents=True, exist_ok=True)
    empty = pd.DataFrame({"stock6": [], "indate": [], "outdate": [], "index_name": []})
    empty.to_parquet(cache_path("hs300"))
    assert members("hs300", "2024-06-28") is None


def test_members_returns_none_on_unreadable_or_shape_mismatched_cache(xy_cache_dir) -> None:
    xy_cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path("hs300").write_bytes(b"not a parquet at all")
    assert members("hs300", "2024-06-28") is None

    wrong = pd.DataFrame({"foo": [1], "bar": [2]})
    wrong.to_parquet(cache_path("hs300"))
    assert members("hs300", "2024-06-28") is None


# ------------------------------------------------------------------ get_universe 优先 / 回退


def test_get_universe_prefers_xingyao_point_in_time(monkeypatch) -> None:
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        universe_service,
        "members",
        lambda name, date=None: calls.append((name, date)) or ["sh.600000", "sz.000001"],
    )
    monkeypatch.setattr(
        market_data, "_fetch_index_constituents", lambda name, date=None: pytest.fail("旧逻辑不该被调用")
    )

    out = market_data.get_universe("hs300", "2024-06-28")
    assert out == ["sh.600000", "sz.000001"]
    assert calls == [("hs300", "2024-06-28")]


def test_get_universe_refreshes_then_uses_xingyao_when_cache_missing(monkeypatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.delenv("QUANTGPT_OFFLINE", raising=False)
    state = {"refreshed": False}

    def fake_members(name: str, date: str | None = None) -> list[str] | None:
        if state["refreshed"]:
            return ["sh.600000"]
        return None

    def fake_refresh(name: str) -> int:
        seen.append(name)
        state["refreshed"] = True
        return 1

    monkeypatch.setattr(universe_service, "members", fake_members)
    monkeypatch.setattr(universe_service, "refresh", fake_refresh)
    monkeypatch.setattr(
        market_data, "_fetch_index_constituents", lambda name, date=None: pytest.fail("星耀成功时不该回退")
    )

    assert market_data.get_universe("csi500", "2024-06-28") == ["sh.600000"]
    assert seen == ["csi500"]


def test_get_universe_reports_missing_xingyao_data(monkeypatch) -> None:
    monkeypatch.setattr(market_data, "CACHE_ONLY", False)
    monkeypatch.delenv("QUANTGPT_OFFLINE", raising=False)
    monkeypatch.setattr(universe_service, "members", lambda name, date=None: None)
    monkeypatch.setattr(universe_service, "refresh", lambda name: 0)
    monkeypatch.setattr(market_data, "_fetch_index_constituents", lambda *a, **k: pytest.fail("retired universe provider"))

    with pytest.raises(ValueError, match="XingYao"):
        market_data.get_universe("hs300", "2024-06-28")


def test_get_universe_reports_xingyao_failure(monkeypatch) -> None:
    from quantgpt.xingyao_client import XingYaoError

    def boom(name: str, date: str | None = None) -> list[str] | None:
        raise XingYaoError("NETWORK", "Connection refused")

    monkeypatch.setattr(universe_service, "members", boom)
    monkeypatch.setattr(market_data, "_fetch_index_constituents", lambda *a, **k: pytest.fail("retired universe provider"))

    with pytest.raises(ValueError, match="XingYao"):
        market_data.get_universe("hs300", "2024-06-28")


def test_get_universe_cache_only_does_not_hit_the_network(monkeypatch) -> None:
    monkeypatch.setattr(market_data, "CACHE_ONLY", True)
    monkeypatch.setattr(universe_service, "members", lambda name, date=None: None)
    monkeypatch.setattr(universe_service, "refresh", lambda name: pytest.fail("缓存模式不该联网刷新"))
    monkeypatch.setattr(market_data, "_fetch_index_constituents", lambda *a, **k: pytest.fail("retired universe provider"))

    with pytest.raises(ValueError, match="XingYao"):
        market_data.get_universe("hs300", "2024-06-28")


def test_get_universe_does_not_derive_csi2000_from_other_sources(monkeypatch) -> None:
    # csi2000 不在 INDEX_CODES：members 抛错 → 回退旧逻辑（不排除它）
    def boom(name: str, date: str | None = None) -> list[str] | None:
        raise UniverseServiceError("不支持的指数: csi2000")

    monkeypatch.setattr(universe_service, "members", boom)
    monkeypatch.setattr(market_data, "_fetch_index_constituents", lambda *a, **k: pytest.fail("retired universe provider"))

    with pytest.raises(ValueError, match="XingYao"):
        market_data.get_universe("csi2000", "2024-06-28")


def test_get_universe_static_universe_still_short_circuits(monkeypatch) -> None:
    monkeypatch.setattr(
        universe_service, "members", lambda name, date=None: pytest.fail("静态池不该走星耀")
    )
    out = market_data.get_universe("small_scale")
    assert out == market_data.UNIVERSES["small_scale"]


# ------------------------------------------------------------------ 真实探针（默认 skip）


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_hs300_point_in_time_is_300(monkeypatch, tmp_path) -> None:
    """真实星耀：hs300 在 2024-06-28 的时点成员必须正好 300 只。"""
    from quantgpt.xingyao_client import XingYao

    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    rows = refresh("hs300", client=XingYao("http://localhost:8686"))
    assert rows > 1000

    members_2024 = ms("hs300", "2024-06-28")
    assert len(members_2024) == 300
    assert all(re.fullmatch(r"(sh|sz|bj)\.\d{6}", c) for c in members_2024)
    assert len(set(members_2024)) == 300

    today = ms("hs300")
    assert len(today) == 300
    assert len(ms("hs300", "2020-06-28")) == 300
    logger.info(
        "[PROBE] refresh rows=%s members('hs300','2024-06-28')=%s members(today)=%s",
        rows,
        len(members_2024),
        len(today),
    )


@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机星耀服务；XY_INTEGRATION=1 才跑")
def test_integration_four_pools_have_the_expected_member_counts(monkeypatch, tmp_path) -> None:
    """T10 真实探针：sz50 / hs300 / zz500 / csi1000 的当前在册成分必须 50/300/500/1000。

    缓存重定向到 tmp_path（不碰 G:/ptrade/data），每个池都真实拉一次全历史成分。
    """
    from quantgpt.xingyao_client import XingYao

    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    expected = {"sz50": 50, "hs300": 300, "zz500": 500, "csi1000": 1000}

    observed: dict[str, int] = {}
    for name, want in expected.items():
        rows = refresh(name, client=XingYao("http://localhost:8686"))
        assert rows > want, (name, rows)
        today_members = ms(name)
        assert len(today_members) == want, (name, len(today_members))
        assert len(set(today_members)) == want
        assert all(re.fullmatch(r"(sh|sz|bj)\.\d{6}", c) for c in today_members)
        observed[name] = len(today_members)

    # 同日互斥是编制规则（沪深300 / 中证500 / 中证1000 不重叠）；上证50 是沪深300 的子集
    hs300 = set(ms("hs300"))
    assert set(ms("sz50")) <= hs300
    assert set(ms("zz500")) & hs300 == set()
    assert set(ms("csi1000")) & hs300 == set()

    logger.info("[PROBE] 四池在册数量=%s", observed)
