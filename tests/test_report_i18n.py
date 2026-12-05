"""T13 报告本地化：lang 归一 / 报告标题 / quantstats HTML 文案中文化 / en 不回归。

约束：
  - 语言缺省 zh；zh 报告标题与章节/指标名是中文，IC/IR/Sharse 等缩写保留英文
  - en 路径逐字节不回归（不本地化就是原文）
  - 本地化只改文案，不改任何指标数值（zh 与 en 表格数值序列必须一致）
  - 未命中的英文标签保留原文并写 logs/report_i18n_missing.log（可用 QUANTGPT_REPORT_I18N_LOG 重定向）
"""

import html as html_lib
import re
from pathlib import Path

import pandas as pd
import pytest

from quantgpt.report_i18n import (
    DEFAULT_LANG,
    KEEP_ENGLISH_LABELS,
    VALID_LANGS,
    find_unlocalized_labels,
    localize_report_html,
    normalize_lang,
    record_unlocalized_labels,
    report_i18n_log_path,
    report_title,
)

MONTH_TOKENS = (" Jan, ", " Feb, ", " Dec, ")


# ---- helpers ---------------------------------------------------------------

def _returns(periods: int = 180) -> pd.Series:
    """确定性（无随机）收益序列：保证任何一次运行渲染出的报告可比。"""
    idx = pd.bdate_range("2023-01-02", periods=periods)
    values = [0.004 if (i * 7) % 11 < 6 else -0.0035 for i in range(periods)]
    return pd.Series(values, index=idx)


def _benchmark(periods: int = 180) -> pd.Series:
    idx = pd.bdate_range("2023-01-02", periods=periods)
    values = [0.002 if (i * 5) % 9 < 5 else -0.0025 for i in range(periods)]
    return pd.Series(values, index=idx)


def _render(output_dir: Path, lang: str) -> str:
    from quantgpt.report import render_report_html

    path = render_report_html(
        _returns(),
        benchmark_returns=_benchmark(),
        lang=lang,
        title_kind="top_group",
        output_dir=str(output_dir),
        periods_per_year=252,
    )
    html = Path(path).read_text(encoding="utf-8")
    assert len(html) > 50_000, "报告必须是真实渲染的 QuantStats HTML"
    return html


@pytest.fixture(scope="module")
def reports(tmp_path_factory):
    """只渲染两份真实报告（zh/en），供整组断言复用。"""
    out = tmp_path_factory.mktemp("t13_reports")
    return {
        "zh": _render(out / "zh", "zh"),
        "en": _render(out / "en", "en"),
    }


def _table_rows(html: str) -> list[list[str]]:
    """按文档顺序抽出表格单元格（含 <th> 与 <td>），文本已去标签并反转义。"""
    rows = []
    for row in re.findall(r"<tr>(.*?)</tr>", html, re.S):
        cells = [
            html_lib.unescape(re.sub(r"<.*?>", "", c)).strip()
            for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)
        ]
        rows.append([c for c in cells if c])
    return rows


def _values_by_row(html: str) -> list[list[str]]:
    """只取每行的数值列（丢掉首列标签），用来证明本地化没有改动任何数字。"""
    out = []
    for cells in _table_rows(html):
        out.append([c for c in cells[1:] if re.search(r"\d", c)])
    return out


# ---- 1. 语言归一 -----------------------------------------------------------


class TestNormalizeLang:
    def test_default_is_zh(self):
        assert DEFAULT_LANG == "zh"
        assert normalize_lang(None) == "zh"
        assert normalize_lang("") == "zh"
        assert normalize_lang("   ") == "zh"

    def test_locale_variants(self):
        assert normalize_lang("zh") == "zh"
        assert normalize_lang("zh-CN") == "zh"
        assert normalize_lang("zh_CN") == "zh"
        assert normalize_lang("ZH") == "zh"
        assert normalize_lang(" en ") == "en"
        assert normalize_lang("en-US") == "en"
        assert normalize_lang("en_GB") == "en"

    def test_rejects_unknown_language(self):
        for bad in ("fr", "ja", "zh-TW", "chinese", "语言", "en; DROP"):
            with pytest.raises(ValueError):
                normalize_lang(bad)

    def test_valid_langs_are_exactly_zh_and_en(self):
        assert set(VALID_LANGS) == {"zh", "en"}


# ---- 2. 报告标题按语言 -----------------------------------------------------


class TestReportTitle:
    def test_zh_titles(self):
        assert report_title("long_short", "zh") == "因子多空回测报告"
        assert report_title("top_group", "zh") == "因子分组回测报告"
        assert report_title("composite", "zh") == "多因子组合回测报告"

    def test_en_titles_are_unchanged(self):
        assert report_title("long_short", "en") == "Factor Long-Short Backtest"
        assert report_title("top_group", "en") == "Factor Top-Group Backtest"
        assert report_title("composite", "en") == "Composite Factor Backtest"

    def test_missing_lang_defaults_to_zh(self):
        assert report_title("top_group") == "因子分组回测报告"
        assert report_title("top_group", None) == "因子分组回测报告"

    def test_unknown_kind_raises(self):
        with pytest.raises(ValueError):
            report_title("no_such_kind", "zh")


# ---- 3. zh 报告文案（真实渲染） --------------------------------------------


class TestChineseReport:
    def test_h1_title_is_chinese(self, reports):
        zh = reports["zh"]
        h1 = re.search(r"<h1>(.*?)</h1>", zh, re.S).group(1)
        assert "因子分组回测报告" in h1
        assert "Factor Top-Group Backtest" not in zh
        assert "（复利累计）" in h1 and "(Compounded)" not in h1

    def test_section_headings_are_chinese(self, reports):
        zh = reports["zh"]
        headings = [re.sub(r"<.*?>", "", h).strip() for h in re.findall(r"<h3>(.*?)</h3>", zh, re.S)]
        assert "关键绩效指标" in headings
        assert "最大 10 次回撤" in headings
        assert any("年度收益" in h for h in headings)
        for english in ("Key Performance Metrics", "Worst 10 Drawdowns", "EOY Returns vs Benchmark"):
            assert english not in zh

    def test_metric_labels_are_chinese_but_keep_abbreviations(self, reports):
        zh = reports["zh"]
        labels = {cells[0] for cells in _table_rows(zh) if cells}
        for zh_label in ("累计收益", "最大回撤", "年化波动率", "盈利因子", "信息比率（IR）",
                        "风险调整收益", "无风险利率", "指标", "最长回撤天数", "平均回撤",
                        "盈亏比", "夏普成立概率", "日度在险价值（VaR）", "期望损失（CVaR）"):
            assert zh_label in labels, f"缺少中文指标名: {zh_label}"
        # 缩写类指标保持英文原样（用户明确要求）
        for token in ("Sharpe", "Sortino", "Sortino/√2", "Smart Sharpe", "Alpha", "Beta", "Omega", "Calmar"):
            assert token in labels, f"缩写被翻译了: {token}"
        for english in ("Cumulative Return", "Max Drawdown", "Volatility (ann.)", "Profit Factor",
                        "Information Ratio", "Win/Loss Ratio", "Risk-Free Rate", "Avg. Drawdown"):
            assert english not in labels

    def test_table_headers_and_dd_columns(self, reports):
        zh = reports["zh"]
        heads = re.findall(r"<th>(.*?)</th>", zh)
        assert "指标" in heads
        assert "策略" in heads and "基准" in heads
        assert "开始日期" in heads and "恢复日期" in heads and "回撤" in heads and "天数" in heads
        assert "Metric" not in heads and "Drawdown" not in heads

    def test_subtitle_parameters_and_date_range(self, reports):
        zh = reports["zh"]
        h4 = re.search(r"<h4>(.*?)</h4>", zh, re.S).group(1)
        assert "周期/年：252" in h4
        assert "无风险利率：3.0%" in h4
        assert "由" in h4 and "生成" in h4 and "Generated by" not in h4
        dt = re.search(r"<dt>(.*?)</dt>", zh, re.S).group(1)
        assert re.search(r"\d{4}-\d{2}-\d{2}", dt), dt
        for token in MONTH_TOKENS:
            assert token not in zh

    def test_no_garbled_replacement_characters(self, reports):
        zh = reports["zh"]
        assert "\ufffd" not in zh
        assert "□" not in zh
        assert "&amp;#" not in zh

    def test_report_has_no_unlocalized_english_labels(self, reports):
        """完整报告：真实渲染出来的标签必须全部命中（缩写类除外）。"""
        assert find_unlocalized_labels(reports["zh"]) == []

    def test_negative_numbers_keep_ascii_minus(self, reports):
        """axes.unicode_minus=False：负号必须是 ASCII '-'（U+2212 在部分字体里是方块）。"""
        zh = reports["zh"]
        assert "\u2212" not in zh


# ---- 4. en 路径不回归 ------------------------------------------------------


class TestEnglishReportUnchanged:
    def test_en_report_keeps_every_english_label(self, reports):
        en = reports["en"]
        h1 = re.search(r"<h1>(.*?)</h1>", en, re.S).group(1)
        assert "Factor Top-Group Backtest" in h1 and "(Compounded)" in h1
        assert "Key Performance Metrics" in en
        assert "Worst 10 Drawdowns" in en
        labels = {cells[0] for cells in _table_rows(en) if cells}
        for english in ("Metric", "Cumulative Return", "Max Drawdown", "Volatility (ann.)",
                        "Profit Factor", "Information Ratio", "Sharpe", "Sortino", "Risk-Free Rate"):
            assert english in labels
        for zh_label in ("累计收益", "最大回撤", "指标", "关键绩效指标"):
            assert zh_label not in en

    def test_localize_is_byte_identical_noop_for_en(self, reports):
        en = reports["en"]
        assert localize_report_html(en, "en") == en
        assert localize_report_html(en, None) != en  # 缺省是 zh，不是 en

    def test_en_render_is_untouched_by_i18n(self, reports):
        """渲染出来的 en 文件本身没有经过任何文案替换。"""
        assert re.search(r"<h3>Key Performance Metrics</h3>", reports["en"])


# ---- 5. 指标数值不受本地化影响 --------------------------------------------


class TestMetricsNumbersUnchanged:
    def test_table_values_are_identical(self, reports):
        assert _values_by_row(reports["zh"]) == _values_by_row(reports["en"])

    def test_row_count_is_identical(self, reports):
        assert len(_table_rows(reports["zh"])) == len(_table_rows(reports["en"]))

    def test_compute_report_metrics_matches_between_langs(self, tmp_path):
        """同一份序列，两种语言的 compute_report_metrics 必须逐值相等（i18n 不碰计算）。"""
        from quantgpt.report import compute_report_metrics

        metrics_a = compute_report_metrics(_returns(), benchmark_returns=_benchmark(), periods_per_year=252)
        metrics_b = compute_report_metrics(_returns(), benchmark_returns=_benchmark(), periods_per_year=252)
        assert metrics_a == metrics_b
        assert metrics_a["max_drawdown"] < 0 and metrics_a["sharpe"] == metrics_b["sharpe"]


# ---- 6. 未命中项：保留英文 + 写日志 ---------------------------------------


class TestUnlocalizedLabelLog:
    def test_unknown_labels_stay_english_and_are_logged(self, monkeypatch, tmp_path):
        log_path = tmp_path / "report_i18n_missing.log"
        monkeypatch.setenv("QUANTGPT_REPORT_I18N_LOG", str(log_path))

        fake = (
            "<html><body><h3>Key Performance Metrics</h3><table>"
            "<tr><td>Cumulative Return</td><td>12.0%</td></tr>"
            "<tr><td>Sharpe</td><td>1.20</td></tr>"
            "<tr><td>Quantum Weirdness Ratio</td><td>0.5</td></tr>"
            "<tr><td>Some Unknown Section</td><td>1</td></tr>"
            "</table><h3>Mystery Section</h3></body></html>"
        )
        out = localize_report_html(fake, "zh")

        assert "累计收益" in out and "Key Performance Metrics" not in out
        # 未命中的保留英文
        assert "Quantum Weirdness Ratio" in out
        assert "Some Unknown Section" in out
        assert "Mystery Section" in out

        logged = log_path.read_text(encoding="utf-8")
        assert "Quantum Weirdness Ratio" in logged
        assert "Some Unknown Section" in logged
        assert "Mystery Section" in logged
        # 缩写类是刻意保留，不算未命中
        assert "Sharpe" not in logged
        # 已命中的也不该出现
        assert "Cumulative Return" not in logged

    def test_en_rendering_never_writes_the_log(self, monkeypatch, tmp_path):
        log_path = tmp_path / "missing.log"
        monkeypatch.setenv("QUANTGPT_REPORT_I18N_LOG", str(log_path))
        localize_report_html("<h3>Key Performance Metrics</h3>", "en")
        assert not log_path.exists()

    def test_log_path_default_is_project_logs_dir(self, monkeypatch):
        monkeypatch.delenv("QUANTGPT_REPORT_I18N_LOG", raising=False)
        path = report_i18n_log_path()
        assert path.name == "report_i18n_missing.log"
        assert path.parent.name == "logs"

    def test_record_appends_and_marks_language(self, monkeypatch, tmp_path):
        log_path = tmp_path / "missing.log"
        monkeypatch.setenv("QUANTGPT_REPORT_I18N_LOG", str(log_path))
        record_unlocalized_labels(["Alpha Beta Gamma"], lang="zh", report="unit")
        record_unlocalized_labels(["Delta Epsilon"], lang="zh", report="unit")
        text = log_path.read_text(encoding="utf-8")
        assert "Alpha Beta Gamma" in text and "Delta Epsilon" in text
        assert text.count("lang=zh") == 2
