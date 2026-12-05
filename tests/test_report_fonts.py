"""T13 图表中文字体：matplotlib rcParams 配置 + 真实报告里的字体证据。

判别式（不是"看起来没乱码"）：
  - 未配置字体时，中文图元一定触发 "Glyph ... missing from font(s)" 且落到 LastResortHE
  - 配置后同一渲染零 missing-glyph 告警、解析到的字体是 CJK 字体、报告 SVG 里出现中文字体的字形子集
"""

import io
import re
import warnings
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import pytest
from matplotlib import font_manager
from matplotlib.font_manager import FontProperties

from quantgpt.report import (
    REQUESTED_REPORT_FONTS,
    chart_font_signature,
    configure_report_fonts,
    installed_font_names,
    render_report_html,
    requested_report_fonts,
    resolve_report_fonts,
)

CJK_TEXT = "累计收益回撤报告"
CJK_NAME_TOKENS = ("yahei", "simhei", "noto sans cjk", "noto sans sc", "simsun", "wenquanyi", "arial unicode")


def _is_cjk_font(name: str) -> bool:
    return any(token in (name or "").lower() for token in CJK_NAME_TOKENS)


def _returns():
    idx = pd.bdate_range("2024-01-02", periods=120)
    return pd.Series([0.003 if i % 3 else -0.002 for i in range(120)], index=idx)


def _benchmark():
    idx = pd.bdate_range("2024-01-02", periods=120)
    return pd.Series([0.001 if i % 2 else -0.001 for i in range(120)], index=idx)


def _draw_chinese_figure():
    """画一张含中文的图，返回 (missing-glyph 告警列表, 解析到的字体路径)。"""
    fig, ax = plt.subplots(figsize=(4, 2))
    ax.set_title(CJK_TEXT)
    ax.set_ylabel("月度收益")
    ax.plot([1, 2, 3], [1, 4, 9])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        fig.canvas.draw()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
    plt.close(fig)
    missing = [str(w.message) for w in caught if "missing from font" in str(w.message)]
    font_path = font_manager.findfont(ax.title.get_fontproperties(), fallback_to_default=False)
    return missing, font_path, buf.getvalue()


# ---- 1. rcParams 配置 ------------------------------------------------------


class TestConfigureReportFonts:
    def test_requested_chain_is_the_one_the_task_asks_for(self):
        assert requested_report_fonts()[:2] == ["Microsoft YaHei", "SimHei"]
        assert "DejaVu Sans" in requested_report_fonts()

    def test_configured_rcparams(self):
        applied = configure_report_fonts()
        assert matplotlib.rcParams["font.family"] == ["sans-serif"]
        assert matplotlib.rcParams["axes.unicode_minus"] is False
        chain = matplotlib.rcParams["font.sans-serif"]
        assert applied["sans_serif"] == list(chain)
        # 中文字体必须排在西文字体之前
        assert _is_cjk_font(chain[0]), chain
        assert "DejaVu Sans" in chain

    def test_resolved_chain_only_contains_installed_fonts(self):
        installed = installed_font_names()
        for name in resolve_report_fonts():
            assert name in installed, f"{name} 不在系统字体里却被写进了回退链"

    def test_required_fonts_are_available_after_registration(self):
        """任务要求的三个字体必须最终能在 font_manager 里解析出来（缺失时走 addfont 补救）。

        回退候选（Noto/WQY 等）是可选的，机器上没有就不进链——那不是缺陷。
        """
        configure_report_fonts()
        installed = installed_font_names()
        for name in REQUESTED_REPORT_FONTS:
            assert name in installed, name

    def test_env_override_wins(self, monkeypatch):
        monkeypatch.setenv("QUANTGPT_REPORT_FONT", "SimHei")
        assert resolve_report_fonts()[0] == "SimHei"
        configure_report_fonts()
        assert matplotlib.rcParams["font.sans-serif"][0] == "SimHei"


# ---- 2. 中文真的能画出来（判别式对照） ------------------------------------


class TestChineseTextRenders:
    def test_baseline_without_configuration_is_broken(self):
        """对照组：Arial 优先时中文必然缺字形——这就是用户看到的乱码。"""
        with matplotlib.rc_context({"font.family": "sans-serif",
                                   "font.sans-serif": ["Arial", "DejaVu Sans"]}):
            missing, font_path, _ = _draw_chinese_figure()
        assert missing, "基线本应出现 missing-glyph 告警"
        assert "arial" in str(font_path).lower(), font_path

    def test_configured_has_no_missing_glyph_warning(self):
        configure_report_fonts()
        missing, font_path, png = _draw_chinese_figure()
        assert missing == [], missing
        assert Path(font_path).exists()
        face = font_manager.get_font(font_path)
        assert _is_cjk_font(face.family_name), face.family_name
        assert len(png) > 1000


# ---- 3. 报告产物里的字体证据 ----------------------------------------------


class TestReportChartFonts:
    @pytest.fixture(scope="class")
    def zh_report(self, tmp_path_factory) -> str:
        out = tmp_path_factory.mktemp("t13_fonts")
        path = render_report_html(
            _returns(), benchmark_returns=_benchmark(), lang="zh",
            title_kind="top_group", output_dir=str(out), periods_per_year=252,
        )
        return Path(path).read_text(encoding="utf-8")

    @pytest.fixture(scope="class")
    def raw_quantstats_report(self, tmp_path_factory) -> str:
        """不经过我们的字体配置，直接让 quantstats 渲染同一份中文报告 = 乱码基线。"""
        import quantstats as qs

        out = tmp_path_factory.mktemp("t13_fonts_raw")
        path = out / "raw.html"
        returns = _returns()
        returns.index = pd.to_datetime(returns.index).normalize()
        returns.name = "策略"
        bench = _benchmark()
        bench.name = "基准"
        # 复现「未修复」状态：Arial 优先、回退链里没有中文字体（quantstats 的原样行为）
        with matplotlib.rc_context({"font.family": "sans-serif",
                                   "font.sans-serif": ["Arial", "DejaVu Sans", "Liberation Sans"]}):
            qs.reports.html(returns, benchmark=bench, output=str(path), title="因子分组回测报告",
                            rf=0.03, match_dates=False, periods_per_year=252,
                            strategy_title="策略", benchmark_title="基准")
        return path.read_text(encoding="utf-8")

    def test_baseline_report_falls_back_to_lastresort(self, raw_quantstats_report):
        sig = chart_font_signature(raw_quantstats_report)
        assert "LastResortHE" in sig, sig
        assert not any(_is_cjk_font(k) for k in sig), sig

    def test_rendered_report_uses_a_cjk_font_and_no_lastresort(self, zh_report):
        sig = chart_font_signature(zh_report)
        assert any(_is_cjk_font(k) for k in sig), sig
        assert "LastResortHE" not in sig, sig

    def test_rendered_report_contains_no_missing_glyph_replacement_artifacts(self, zh_report):
        assert "\ufffd" not in zh_report and "□" not in zh_report

    def test_rendering_restores_quantstats_chart_fontname_defaults(self):
        """字体补丁是作用域内的，渲染完必须还原第三方模块的默认值。"""
        from quantstats._plotting import core as qs_core

        before = qs_core.plot_timeseries.__defaults__
        out = Path(__file__).resolve().parents[1] / "data" / "tmp"
        render_report_html(_returns(), benchmark_returns=_benchmark(), lang="zh",
                           output_dir=str(out), periods_per_year=252)
        assert qs_core.plot_timeseries.__defaults__ == before
