"""T12 报告过滤：摘要字段提取与过滤谓词的单测（纯函数，不碰 HTTP/DB）。

硬口径（写在这里就是为了让它不能被悄悄放宽）：
- 缺失/非数值/NaN 的指标一律 None，绝不返回 0 冒充；真实的 0 必须保留为 0.0。
- 摘要字段与存储口径一致：年化/换手/回撤是小数（0.12 = 12%），max_drawdown 取幅度（正数）。
- 启用某个数值条件时，该指标缺失的任务被排除。
"""

import math

import pytest

from quantgpt.task_filters import (
    GRADE_VALUES,
    NUMERIC_FILTER_PARAMS,
    SUMMARY_FIELDS,
    attach_report_summary,
    extract_report_summary,
    matches_report_filters,
    parse_report_filters,
)


def _full_result() -> dict:
    return {
        "backtest_summary": {
            "long_short_sharpe": 2.5,
            "long_short_annual": 0.3,
            "ic_mean": 0.08,
            "rank_ic_mean": 0.09,
            "ic_ir": 1.4,
            "turnover": 0.2,
        },
        "metrics": {"max_drawdown": -0.12},
        "scoring": {"score": 88.0, "grade": "A"},
        "interpretation": {"rating": "A"},
        "params": {"expression": "rank(close)"},
    }


class TestExtractReportSummary:
    def test_summary_keys_are_complete(self):
        summary = extract_report_summary({"task_id": "x", "status": "completed", "result": _full_result()})
        assert set(summary.keys()) == set(SUMMARY_FIELDS)

    def test_numeric_fields_match_stored_values(self):
        summary = extract_report_summary({
            "status": "completed",
            "expression": "rank(close)",
            "created_at": "2026-12-05T10:00:00+00:00",
            "result": _full_result(),
        })
        assert summary["ls_sharpe"] == 2.5
        assert summary["ls_annual"] == 0.3
        assert summary["ic_mean"] == 0.08
        assert summary["ic_ir"] == 1.4
        assert summary["turnover"] == 0.2
        assert summary["score"] == 88.0
        assert summary["grade"] == "A"
        assert summary["status"] == "completed"
        assert summary["created_at"] == "2026-12-05T10:00:00+00:00"
        assert summary["expression"] == "rank(close)"

    def test_missing_result_gives_all_null_not_zero(self):
        summary = extract_report_summary({"task_id": "x", "status": "completed"})
        for field in ("ls_sharpe", "ls_annual", "ic_mean", "ic_ir", "turnover", "max_drawdown", "score", "grade"):
            assert summary[field] is None, f"{field} 缺失必须是 None，不能是 0"

    def test_real_zero_is_kept_as_zero(self):
        task = {
            "status": "completed",
            "result": {
                "backtest_summary": {"long_short_sharpe": 0, "ic_mean": 0.0, "turnover": 0},
                "metrics": {"max_drawdown": 0},
                "scoring": {"score": 0, "grade": "D"},
            },
        }
        summary = extract_report_summary(task)
        assert summary["ls_sharpe"] == 0.0
        assert summary["ic_mean"] == 0.0
        assert summary["turnover"] == 0.0
        assert summary["max_drawdown"] == 0.0
        assert summary["score"] == 0.0
        assert summary["grade"] == "D"

    def test_nan_inf_and_strings_are_null(self):
        task = {
            "status": "completed",
            "result": {
                "backtest_summary": {
                    "long_short_sharpe": float("nan"),
                    "long_short_annual": float("inf"),
                    "ic_mean": "0.05",
                    "ic_ir": None,
                    "turnover": True,
                },
                "metrics": {"max_drawdown": "abc"},
                "scoring": {"score": "high", "grade": "A+"},
            },
        }
        summary = extract_report_summary(task)
        assert summary["ls_sharpe"] is None
        assert summary["ls_annual"] is None
        assert summary["ic_mean"] is None
        assert summary["ic_ir"] is None
        assert summary["turnover"] is None
        assert summary["max_drawdown"] is None
        assert summary["score"] is None
        assert summary["grade"] is None

    def test_max_drawdown_is_reported_as_magnitude(self):
        # quantstats 存的是负数；过滤与展示都要按幅度（正数）理解
        for stored, expected in ((-0.18, 0.18), (0.0, 0.0), (None, None)):
            task = {"status": "completed", "result": {"metrics": {"max_drawdown": stored}}}
            summary = extract_report_summary(task)
            assert summary["max_drawdown"] == expected

    def test_ic_falls_back_to_rank_ic_when_only_rank_ic_exists(self):
        task = {"status": "completed", "result": {"backtest_summary": {"rank_ic_mean": 0.042}}}
        summary = extract_report_summary(task)
        assert summary["ic_mean"] == 0.042

    def test_grade_precedence_and_wq_rating_fallback(self):
        task = {"status": "completed", "result": {"scoring": {"grade": "B"}, "backtest_summary": {"wq_rating": "A"}}}
        assert extract_report_summary(task)["grade"] == "B"
        task = {"status": "completed", "result": {"backtest_summary": {"wq_rating": "a"}}}
        assert extract_report_summary(task)["grade"] == "A"
        task = {"status": "completed", "result": {"backtest_summary": {"wq_rating": "unknown"}}}
        assert extract_report_summary(task)["grade"] is None

    def test_expression_falls_back_to_result_params(self):
        task = {"status": "completed", "result": {"params": {"expression": "rank(volume)"}}}
        assert extract_report_summary(task)["expression"] == "rank(volume)"
        assert extract_report_summary("not-a-dict") == {k: None for k in SUMMARY_FIELDS}

    def test_attach_report_summary_does_not_mutate_result(self):
        result = _full_result()
        task = {"task_id": "x", "status": "completed", "result": result}
        out = attach_report_summary(task)
        assert out["ls_sharpe"] == 2.5
        assert out["result"] is result
        assert "ls_sharpe" not in result


class TestParseReportFilters:
    def test_empty_and_blank_values_are_no_op(self):
        assert parse_report_filters({}) == {}
        assert parse_report_filters({"min_ls_sharpe": "", "max_ic": "  ", "grade": ""}) == {}

    def test_numeric_strings_are_parsed(self):
        assert parse_report_filters({"min_ls_sharpe": "1.5", "max_drawdown": "0.4"}) == {
            "min_ls_sharpe": 1.5,
            "max_drawdown": 0.4,
        }

    def test_grade_is_uppercased(self):
        assert parse_report_filters({"grade": "b"}) == {"grade": "B"}
        assert set(GRADE_VALUES) == {"A", "B", "C", "D"}

    def test_rejects_non_numeric(self):
        with pytest.raises(ValueError):
            parse_report_filters({"min_ls_sharpe": "abc"})

    def test_rejects_reversed_interval(self):
        with pytest.raises(ValueError) as exc:
            parse_report_filters({"min_ls_sharpe": 2.0, "max_ls_sharpe": 1.0})
        assert "min_ls_sharpe" in str(exc.value)
        with pytest.raises(ValueError):
            parse_report_filters({"min_ic_ir": 1.0, "max_ic_ir": -1.0})

    def test_rejects_negative_limits_for_turnover_and_drawdown(self):
        with pytest.raises(ValueError):
            parse_report_filters({"max_turnover": -0.1})
        with pytest.raises(ValueError):
            parse_report_filters({"max_drawdown": -0.1})

    def test_rejects_nan_and_collects_every_bad_param(self):
        with pytest.raises(ValueError) as exc:
            parse_report_filters({"min_score": float("nan"), "grade": "E"})
        text = str(exc.value)
        assert "min_score" in text and "grade" in text

    def test_all_documented_params_are_supported(self):
        expected = {
            "min_ls_sharpe", "max_ls_sharpe", "min_ls_annual", "max_ls_annual",
            "min_ic", "max_ic", "min_ic_ir", "max_ic_ir",
            "max_turnover", "max_drawdown", "min_score",
        }
        assert set(NUMERIC_FILTER_PARAMS.keys()) == expected
        parsed = parse_report_filters({k: 0.0 for k in expected})
        assert set(parsed.keys()) == expected


class TestMatchesReportFilters:
    def _summary(self, **overrides) -> dict:
        base = extract_report_summary({"status": "completed", "result": _full_result()})
        base.update(overrides)
        return base

    def test_no_filters_match_everything(self):
        assert matches_report_filters(self._summary(), {}) is True
        assert matches_report_filters(extract_report_summary({}), {}) is True

    @pytest.mark.parametrize("param,limit,expected", [
        ("min_ls_sharpe", 2.0, True),
        ("min_ls_sharpe", 3.0, False),
        ("max_ls_sharpe", 3.0, True),
        ("max_ls_sharpe", 2.0, False),
        ("min_ls_annual", 0.2, True),
        ("max_ls_annual", 0.2, False),
        ("min_ic", 0.05, True),
        ("max_ic", 0.05, False),
        ("min_ic_ir", 1.0, True),
        ("max_ic_ir", 1.0, False),
        ("max_turnover", 0.5, True),
        ("max_turnover", 0.1, False),
        ("max_drawdown", 0.5, True),
        ("max_drawdown", 0.1, False),
        ("min_score", 80.0, True),
        ("min_score", 90.0, False),
    ])
    def test_bound_semantics(self, param, limit, expected):
        summary = self._summary()
        assert matches_report_filters(summary, {param: limit}) is expected

    def test_bounds_are_inclusive(self):
        summary = self._summary()
        assert matches_report_filters(summary, {"min_ls_sharpe": 2.5}) is True
        assert matches_report_filters(summary, {"max_ls_sharpe": 2.5}) is True

    @pytest.mark.parametrize("param", sorted(NUMERIC_FILTER_PARAMS))
    def test_missing_metric_is_excluded_when_that_condition_is_active(self, param):
        summary = extract_report_summary({"status": "completed"})
        assert matches_report_filters(summary, {param: 0.0}) is False

    def test_missing_metric_still_matches_unrelated_conditions(self):
        summary = extract_report_summary({"status": "completed"})
        summary["grade"] = "A"
        assert matches_report_filters(summary, {"grade": "A"}) is True

    def test_grade_condition(self):
        summary = self._summary()
        assert matches_report_filters(summary, {"grade": "A"}) is True
        assert matches_report_filters(summary, {"grade": "C"}) is False
        assert matches_report_filters(extract_report_summary({}), {"grade": "A"}) is False

    def test_combined_and(self):
        summary = self._summary()
        assert matches_report_filters(summary, {
            "min_ls_sharpe": 2.0,
            "max_ls_annual": 0.5,
            "min_ic": 0.05,
            "max_turnover": 0.3,
            "max_drawdown": 0.2,
            "min_score": 80.0,
            "grade": "A",
        }) is True
        # 任一条件不满足即整体不命中
        assert matches_report_filters(summary, {
            "min_ls_sharpe": 2.0,
            "max_turnover": 0.3,
            "min_score": 95.0,
        }) is False

    def test_matches_never_mutates_the_summary(self):
        summary = self._summary()
        before = dict(summary)
        matches_report_filters(summary, parse_report_filters({"min_ls_sharpe": "1"}))
        assert summary == before

    def test_unknown_filter_params_do_not_change_the_result(self):
        summary = self._summary()
        assert matches_report_filters(summary, {"status": "completed"}) is True
        assert math.isnan(summary["ls_sharpe"]) is False
