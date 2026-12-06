"""T25 因子库同簇审查脚本单测（mock HTTP，不连真实服务）。

口径（计划_评价口径可配置化_v2.md §8 / §9 T25）：
- 默认 dry-run：只出报告，一次 PATCH 都不发；
- --apply-tags 只写 tags（PATCH body 只允许 {"tags": [...]}，其他字段一律不动）；
- **没有删除模式**，任何路径都不发 DELETE；
- |ρ| >= threshold 归簇；ρ <= -threshold 判镜像（mirror_of）；同族不同窗口（variant_of）；
  其余同簇成员 cluster_of；每簇保留 LS>0 方向且子区间同号率高者。

纪律：全部走注入的 transport（假 API），不碰 8003、不碰数据库、不写真实 reports 目录。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_OPS = _REPO / "scripts" / "ops"
if not (_OPS / "factor_library_dedupe.py").exists():
    pytest.skip(f"缺少 {_OPS / 'factor_library_dedupe.py'}", allow_module_level=True)
sys.path.insert(0, str(_OPS))

import factor_library_dedupe as fld  # noqa: E402


# ------------------------------------------------------------------ 假 API


def _factor(fid: str, expr: str, *, ls: float | None = None, ic_wr: float | None = None,
            tags: list[str] | None = None, name: str | None = None) -> dict:
    summary: dict = {}
    if ls is not None:
        summary["long_short_sharpe"] = ls
    if ic_wr is not None:
        summary["ic_win_rate"] = ic_wr
    return {
        "id": fid,
        "expression": expr,
        "name": name or f"因子 {fid}",
        "note": "既有备注，不该被改",
        "tags": list(tags or ["ma", "reversal"]),
        "metrics": {"sharpe": 1.27},
        "backtest_summary": summary,
        "params": {"universe": "hs300", "start_date": "2023-01-01", "end_date": "2025-12-31"},
        "category": "custom",
        "report_url": "/api/v1/reports/x.html",
    }


def _matrix(ids: list[str], rhos: dict[tuple[str, str], float]) -> dict:
    n = len(ids)
    matrix = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for (a, b), rho in rhos.items():
        i, j = ids.index(a), ids.index(b)
        matrix[i][j] = matrix[j][i] = rho
    return {"labels": list(ids), "matrix": matrix}


class FakeApi:
    """记录所有 HTTP 调用；PATCH 只把 tags 写回内存副本。"""

    def __init__(self, factors: list[dict], correlations: dict[tuple, dict] | None = None,
                 *, fail_correlation: bool = False, fail_patch: set[str] | None = None,
                 fail_list: bool = False, transport_error: Exception | None = None,
                 rho_fn=None) -> None:
        self.factors = {f["id"]: json.loads(json.dumps(f)) for f in factors}
        self.order = [f["id"] for f in factors]
        self.correlations = correlations or {}
        self.rho_fn = rho_fn
        self.fail_correlation = fail_correlation
        self.fail_patch = fail_patch or set()
        self.fail_list = fail_list
        self.transport_error = transport_error
        self.calls: list[tuple[str, str, dict | None]] = []

    def transport(self, method: str, url: str, payload: dict | None):
        self.calls.append((method, url, payload))
        if self.transport_error is not None:
            raise self.transport_error
        if method == "GET" and url.endswith("/api/v1/factors"):
            if self.fail_list:
                raise fld.ApiError("因子库列表不可用（mock 503）")
            items = [self.factors[i] for i in self.order]
            return {"factors": items, "categories": {}, "total": len(items)}
        if method == "POST" and url.endswith("/api/v1/factor-correlation"):
            if self.fail_correlation:
                raise fld.ApiError("factor-correlation 计算失败（mock 500）")
            ids = [item["label"] for item in payload["factors"]]
            if self.rho_fn is not None:
                return _matrix(ids, {(a, b): self.rho_fn(a, b)
                                     for i, a in enumerate(ids) for b in ids[i + 1:]})
            key = tuple(ids)
            if key not in self.correlations:
                raise fld.ApiError(f"mock 没有为 {key} 准备相关性")
            return self.correlations[key]
        if method == "PATCH":
            fid = url.rstrip("/").split("/")[-1]
            if fid in self.fail_patch:
                raise fld.ApiError(f"PATCH 失败（mock 404）：{fid}")
            self.factors[fid]["tags"] = list(payload["tags"])
            return self.factors[fid]
        raise AssertionError(f"意外的调用：{method} {url}")

    def client(self) -> fld.ApiClient:
        return fld.ApiClient("http://mock", transport=self.transport)

    def methods(self, method: str) -> list[tuple[str, dict | None]]:
        return [(url, payload) for (m, url, payload) in self.calls if m == method]

    def tags_of(self, fid: str) -> list[str]:
        return list(self.factors[fid]["tags"])


def _cfg(tmp_path: Path, **kwargs) -> fld.Config:
    defaults = {
        "base_url": "http://mock",
        "report_path": str(tmp_path / "review.md"),
        "universe": "hs300",
        "start_date": "2023-01-01",
        "end_date": "2025-12-31",
    }
    defaults.update(kwargs)
    return fld.Config(**defaults)


# ------------------------------------------------------------------ 1. dry-run 不写


def test_dry_run_issues_no_patch(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,20))", ls=1.2),
        _factor("b", "rank(-ts_mean(close,20))", ls=-1.2),
    ]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): -0.93})})
    summary = fld.run(_cfg(tmp_path), api.client())

    assert api.methods("PATCH") == []
    assert summary["mode"] == "dry-run"
    assert summary["applied"] == 0
    assert api.tags_of("a") == ["ma", "reversal"]  # 库内容逐字不变
    text = Path(summary["report_path"]).read_text(encoding="utf-8")
    assert "dry-run" in text
    assert "mirror_of:a" in text  # 报告里写清「本应打什么标签」


# ------------------------------------------------------------------ 2. apply 只改 tags


def test_apply_tags_changes_only_tags(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,20))", ls=1.2, tags=["ma", "keep-me"]),
        _factor("b", "rank(-ts_mean(close,20))", ls=-1.2, tags=["reversal"]),
    ]
    before = json.loads(json.dumps({f["id"]: f for f in factors}))
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): -0.93})})
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())

    patches = api.methods("PATCH")
    assert len(patches) == 1
    url, payload = patches[0]
    assert url.endswith("/api/v1/factors/b")
    assert set(payload.keys()) == {"tags"}  # 其他字段一律不发
    assert api.methods("DELETE") == []

    tags = api.tags_of("b")
    assert "reversal" in tags  # 既有标签保留
    assert "mirror_of:a" in tags
    for fid, original in before.items():  # 除 tags 外逐字段不变
        got = api.factors[fid]
        assert {k: v for k, v in got.items() if k != "tags"} == {k: v for k, v in original.items() if k != "tags"}
    assert summary["applied"] == 1


def test_existing_dedupe_tags_are_replaced_not_accumulated(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,20))", ls=1.2),
        _factor("b", "rank(-ts_mean(close,20))", ls=-1.2, tags=["stale", "cluster_of:zzz"]),
    ]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): -0.93})})
    fld.run(_cfg(tmp_path, apply_tags=True), api.client())
    tags = api.tags_of("b")
    assert "stale" in tags
    assert "cluster_of:zzz" not in tags
    assert tags.count("mirror_of:a") == 1


# ------------------------------------------------------------------ 3. 阈值边界


@pytest.mark.parametrize("rho,should_cluster", [(0.85, True), (0.851, True), (0.8499, False)])
def test_threshold_boundary_is_inclusive(tmp_path, rho, should_cluster) -> None:
    factors = [_factor("a", "rank(ts_mean(close,20))", ls=1.2), _factor("b", "rank(volume)", ls=0.4)]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): rho})})
    summary = fld.run(_cfg(tmp_path), api.client())
    assert (summary["cluster_count"] == 1) is should_cluster
    assert (summary["unclustered"] == 2) is (not should_cluster)


def test_threshold_flag_is_honoured(tmp_path) -> None:
    factors = [_factor("a", "rank(ts_mean(close,20))", ls=1.2), _factor("b", "rank(volume)", ls=0.4)]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): 0.7})})
    strict = fld.run(_cfg(tmp_path, threshold=0.85), api.client())
    loose = fld.run(_cfg(tmp_path, threshold=0.6), api.client())
    assert strict["cluster_count"] == 0
    assert loose["cluster_count"] == 1


# ------------------------------------------------------------------ 4. 镜像对


def test_mirror_pair_tags_and_keeper_prefers_positive_ls(tmp_path) -> None:
    factors = [
        _factor("a", "rank(-ts_mean(close,20))", ls=-1.4, ic_wr=0.9),  # 方向反、同号率更高
        _factor("b", "rank(ts_mean(close,20))", ls=0.3, ic_wr=0.6),
    ]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): -0.95})})
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())

    assert summary["keeper_ids"] == ["b"]  # LS>0 方向优先于同号率
    assert "mirror_of:b" in api.tags_of("a")
    assert fld.tag_of_kind(api.tags_of("a"), "mirror_of") == "mirror_of:b"
    assert api.tags_of("b") == ["ma", "reversal"]  # 保留者不打标签


def test_negative_below_threshold_is_not_a_cluster(tmp_path) -> None:
    factors = [_factor("a", "rank(ts_mean(close,20))", ls=1.2), _factor("b", "rank(volume)", ls=0.4)]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): -0.849})})
    summary = fld.run(_cfg(tmp_path), api.client())
    assert summary["cluster_count"] == 0
    assert summary["action_count"] == 0


# ------------------------------------------------------------------ 5. 同族不同窗口


def test_variant_of_same_family_different_window(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,60))", ls=1.1),
        _factor("b", "rank(ts_mean(close,20))", ls=0.8),
    ]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): 0.91})})
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())

    tags = api.tags_of("b")
    assert fld.tag_of_kind(tags, "variant_of") == "variant_of:rank(ts_mean(close,60))"
    assert summary["actions"][0]["kind"] == "variant_of"


def test_family_edge_clusters_even_when_correlation_is_low(tmp_path) -> None:
    """同族不同窗口必须归同簇（计划 §8），即使相关性没到阈值。"""
    factors = [
        _factor("a", "rank(ts_stddev(close,60))", ls=1.1),
        _factor("b", "rank(ts_stddev(close,5))", ls=0.2),
    ]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): 0.31})})
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())
    assert summary["cluster_count"] == 1
    assert fld.tag_of_kind(api.tags_of("b"), "variant_of") == "variant_of:rank(ts_stddev(close,60))"


def test_family_signature_ignores_window_numbers() -> None:
    assert fld.family_signature("rank(ts_mean(close, 60))") == fld.family_signature("rank(ts_mean(close,5))")
    assert fld.family_signature("rank(ts_mean(close,60))") != fld.family_signature("rank(ts_stddev(close,60))")


# ------------------------------------------------------------------ 6. cluster_of 兜底


def test_cluster_of_for_unrelated_expressions(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,20))", ls=1.2),
        _factor("b", "rank(volume)", ls=0.9),
    ]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): 0.9})})
    fld.run(_cfg(tmp_path, apply_tags=True), api.client())
    assert "cluster_of:a" in api.tags_of("b")


def test_keeper_selection_by_sub_period_sign_rate_when_ls_missing(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,20))", ic_wr=0.52),
        _factor("b", "rank(volume)", ic_wr=0.88),
    ]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): 0.9})})
    summary = fld.run(_cfg(tmp_path), api.client())
    assert summary["keeper_ids"] == ["b"]


def test_keeper_selection_when_both_ls_negative(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,20))", ls=-1.9, ic_wr=0.51),
        _factor("b", "rank(volume)", ls=-0.2, ic_wr=0.83),
    ]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): 0.9})})
    summary = fld.run(_cfg(tmp_path), api.client())
    assert summary["keeper_ids"] == ["b"]


# ------------------------------------------------------------------ 7. 空库 / 单因子


def test_empty_library_is_not_an_error(tmp_path) -> None:
    api = FakeApi([])
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())
    text = Path(summary["report_path"]).read_text(encoding="utf-8")
    assert summary["factor_count"] == 0
    assert summary["exit_code"] == 0
    assert api.methods("POST") == []  # 空库连相关性都不请求
    assert api.methods("PATCH") == []
    assert "无同簇" in text


def test_single_factor_is_not_an_error_and_calls_no_correlation(tmp_path) -> None:
    api = FakeApi([_factor("a", "rank(ts_mean(close,20))", ls=1.2)])
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())
    text = Path(summary["report_path"]).read_text(encoding="utf-8")
    assert summary["exit_code"] == 0
    assert api.methods("POST") == []
    assert api.methods("PATCH") == []
    assert summary["cluster_count"] == 0
    assert summary["unclustered"] == 1
    assert "无同簇" in text
    assert "a" in text  # 未归簇因子仍逐条列出


# ------------------------------------------------------------------ 8. API 失败降级


def test_correlation_failure_degrades_to_unclustered(tmp_path) -> None:
    factors = [_factor("a", "rank(ts_mean(close,20))", ls=1.2), _factor("b", "rank(volume)", ls=0.4)]
    api = FakeApi(factors, fail_correlation=True)
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())
    text = Path(summary["report_path"]).read_text(encoding="utf-8")
    assert summary["cluster_count"] == 0
    assert summary["action_count"] == 0
    assert api.methods("PATCH") == []
    assert summary["degraded_batches"] >= 1
    assert "降级" in text


def test_unexpected_transport_error_is_wrapped_as_api_error(tmp_path) -> None:
    factors = [_factor("a", "rank(ts_mean(close,20))"), _factor("b", "rank(volume)")]
    api = FakeApi(factors, transport_error=TimeoutError("boom"))
    with pytest.raises(fld.ApiError):
        fld.run(_cfg(tmp_path), api.client())


def test_list_failure_makes_main_return_2(tmp_path, capsys) -> None:
    api = FakeApi([], fail_list=True)
    code = fld.main(["--base-url", "http://mock", "--report", str(tmp_path / "r.md")],
                    client=api.client())
    assert code == 2
    assert "因子库列表不可用" in capsys.readouterr().out


def test_patch_failure_is_reported_and_does_not_abort(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,20))", ls=1.2),
        _factor("b", "rank(-ts_mean(close,20))", ls=-1.2),
        _factor("c", "rank(-ts_mean(close,20))*1", ls=-0.4),
    ]
    ids = ["a", "b", "c"]
    api = FakeApi(factors, {("a", "b", "c"): _matrix(ids, {("a", "b"): -0.93, ("a", "c"): -0.9, ("b", "c"): 0.9})},
                  fail_patch={"c"})
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())
    assert summary["applied"] == 1
    assert summary["failed"] == ["c"]
    assert "c" in Path(summary["report_path"]).read_text(encoding="utf-8")
    assert "mirror_of:a" in api.tags_of("b")


# ------------------------------------------------------------------ 9. 批量分块（API 上限 2..10）


def test_correlation_batches_cover_every_pair_and_respect_limit() -> None:
    factors = [_factor(f"f{i}", f"rank(ts_mean(close,{i + 2}))") for i in range(12)]
    batches = fld.correlation_batches(factors)
    assert batches, "12 个因子必须产生批次"
    assert all(2 <= len(b) <= 10 for b in batches)
    seen = set()
    for b in batches:
        ids = [f["id"] for f in b]
        assert len(set(ids)) == len(ids)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                seen.add(frozenset((ids[i], ids[j])))
    expected = {frozenset((factors[i]["id"], factors[j]["id"]))
                for i in range(len(factors)) for j in range(i + 1, len(factors))}
    assert seen == expected
    assert len([b for b in batches if len(b) > 10]) == 0


def test_large_cluster_tags_all_non_keepers(tmp_path) -> None:
    factors = [_factor(f"f{i}", f"rank(ts_mean(close,{i + 2}))", ls=0.1 * (i % 3) - 0.1) for i in range(12)]
    ids = [f["id"] for f in factors]
    api = FakeApi(factors, rho_fn=lambda a, b: 0.9)
    summary = fld.run(_cfg(tmp_path, apply_tags=True), api.client())
    assert summary["degraded_batches"] == 0  # 分批都取到了
    assert len(api.methods("POST")) > 1  # 12 个因子必然拆成多批
    assert summary["cluster_count"] == 1
    assert summary["action_count"] == 11
    assert len(summary["keeper_ids"]) == 1
    assert all(fld.tag_of_kind(api.tags_of(fid), "variant_of") or fld.tag_of_kind(api.tags_of(fid), "cluster_of")
               for fid in ids if fid != summary["keeper_ids"][0])
    assert all("ma" in api.tags_of(fid) and "reversal" in api.tags_of(fid) for fid in ids)  # 既有标签不动


# ------------------------------------------------------------------ 10. 报告结构 / 无删除模式


def test_report_shows_near_threshold_pairs(tmp_path) -> None:
    """「无同簇」必须带证据：报告要列出 |ρ| 最高的对，并对近阈值对给出人工复核提示。"""
    factors = [_factor("a", "rank(ts_mean(close,20))", ls=1.2), _factor("b", "rank(volume)", ls=0.4)]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): 0.8})})
    summary = fld.run(_cfg(tmp_path), api.client())
    text = Path(summary["report_path"]).read_text(encoding="utf-8")
    assert "相关性明细" in text
    assert "+0.8000" in text
    assert "近阈值（建议人工复核）" in text
    assert summary["cluster_count"] == 0


def test_report_marks_mirror_pairs(tmp_path) -> None:
    factors = [_factor("a", "rank(ts_mean(close,20))", ls=1.2), _factor("b", "rank(-ts_mean(close,20))", ls=-1.2)]
    api = FakeApi(factors, {("a", "b"): _matrix(["a", "b"], {("a", "b"): -0.93})})
    summary = fld.run(_cfg(tmp_path), api.client())
    text = Path(summary["report_path"]).read_text(encoding="utf-8")
    assert "-0.9300" in text
    assert "镜像同簇" in text
    assert summary["cluster_count"] == 1


def test_report_contains_required_sections(tmp_path) -> None:
    factors = [
        _factor("a", "rank(ts_mean(close,60))", ls=1.2),
        _factor("b", "rank(ts_mean(close,20))", ls=0.6),
        _factor("c", "rank(volume)", ls=0.2),
    ]
    ids = ["a", "b", "c"]
    api = FakeApi(factors, {tuple(ids): _matrix(ids, {("a", "b"): 0.9, ("a", "c"): 0.1, ("b", "c"): 0.2})})
    summary = fld.run(_cfg(tmp_path), api.client())
    text = Path(summary["report_path"]).read_text(encoding="utf-8")
    for heading in ("相关性明细", "簇表", "保留者", "标签清单", "未归簇", "只读"):
        assert heading in text
    assert "0.85" in text  # 阈值写进报告


def test_no_delete_mode_and_no_delete_calls(tmp_path) -> None:
    with pytest.raises(SystemExit):
        fld.main(["--delete", "--report", str(tmp_path / "r.md")])
    help_text = _capture_help()
    assert "--delete" not in help_text
    assert "不提供删除" in help_text or "不删除" in help_text


def _capture_help() -> str:
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with pytest.raises(SystemExit):
        with redirect_stdout(buf):
            fld.build_parser().parse_args(["--help"])
    return buf.getvalue()
