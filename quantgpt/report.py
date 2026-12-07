"""Report generation + metrics extraction — QuantGPT
Copyright (c) 2026 Miasyster. Licensed under the MIT License.
https://github.com/Miasyster/QuantGPT

报告语言（T13）：``lang`` 决定报告标题与 HTML 文案（zh 默认 / en 原样）；
渲染前统一配置 matplotlib 中文字体，避免图表里的中文变成方块。
"""

import contextlib
import logging
import os
import re

import matplotlib

matplotlib.use("Agg")  # non-interactive backend, must be before any pyplot import
from pathlib import Path

import pandas as pd
from matplotlib import font_manager

from .report_i18n import localize_report_html, normalize_lang, report_series_names, report_title

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

# ---- 图表字体（中文乱码修复）---------------------------------------------

#: 请求的字体顺序；后面接常见中文字体做回退，DejaVu Sans 兜底保证西文不缺字。
REQUESTED_REPORT_FONTS: tuple[str, ...] = ("Microsoft YaHei", "SimHei", "DejaVu Sans")
REPORT_FONT_FALLBACKS: tuple[str, ...] = (
    "Noto Sans SC", "Noto Sans CJK SC", "SimSun", "NSimSun", "KaiTi", "FangSong",
    "WenQuanYi Zen Hei", "Arial Unicode MS", "DejaVu Sans",
)

#: 字体没被 font_manager 收录时（字体缓存过期/新装字体）用文件名直接补注册。
_FONT_FILE_HINTS: dict[str, tuple[str, ...]] = {
    "Microsoft YaHei": ("msyh.ttc", "msyh.ttf", "msyhbd.ttc", "msyhl.ttc"),
    "SimHei": ("simhei.ttf",),
    "SimSun": ("simsun.ttc", "simsunb.ttf"),
    "Noto Sans SC": ("NotoSansCJK-Regular.ttc", "NotoSansSC-Regular.otf", "NotoSansCJKsc-Regular.otf"),
    "WenQuanYi Zen Hei": ("wqy-zenhei.ttc", "wqy-microhei.ttc"),
}

_SYSTEM_FONT_DIRS: tuple[str, ...] = (
    r"C:/Windows/Fonts",
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    "/Library/Fonts",
    "~/Library/Fonts",
)

_CJK_FONT_TOKENS: tuple[str, ...] = (
    "yahei", "simhei", "simsun", "nsimsum", "noto sans cjk", "noto sans sc",
    "wenquanyi", "arial unicode", "kaiti", "fangsong", "source han", "msyh", "heiti",
)

#: matplotlib 把字形内嵌成 ``#<字体名>-<码位>``：这就是「图表到底用了什么字体」的证据。
_CHART_FONT_ID_RE = re.compile(r'(?:xlink:href|id)="#([A-Za-z][A-Za-z0-9 _]{1,40})-')


def requested_report_fonts() -> list[str]:
    """配置请求的字体链（``QUANTGPT_REPORT_FONT`` 可整体覆盖，逗号分隔）。"""
    override = os.environ.get("QUANTGPT_REPORT_FONT", "").strip()
    if override:
        names = [x.strip() for x in override.split(",") if x.strip()]
        if names:
            return names + ["DejaVu Sans"]
    return list(REQUESTED_REPORT_FONTS) + [f for f in REPORT_FONT_FALLBACKS if f not in REQUESTED_REPORT_FONTS]


def installed_font_names() -> set[str]:
    """当前 font_manager 里可用的字体名。"""
    return {f.name for f in font_manager.fontManager.ttflist}


def is_cjk_font_name(name: str) -> bool:
    return any(token in (name or "").lower() for token in _CJK_FONT_TOKENS)


def _register_missing_font_files() -> list[str]:
    """把已知字体文件 addfont 进 font_manager（缺字体 / 字体缓存过期的补救路径）。"""
    registered: list[str] = []
    for name, hints in _FONT_FILE_HINTS.items():
        if name in installed_font_names():
            continue
        for hint in hints:
            candidate = None
            for directory in _SYSTEM_FONT_DIRS:
                probe = Path(os.path.expandvars(os.path.expanduser(directory))) / hint
                if probe.is_file():
                    candidate = probe
                    break
            if candidate is None:
                continue
            try:
                font_manager.fontManager.addfont(str(candidate))
            except (RuntimeError, ValueError, OSError) as exc:
                logger.warning("字体注册失败 %s: %s", candidate, exc)
                continue
            if name in installed_font_names():
                registered.append(name)
                logger.info("已注册报告字体: %s (%s)", name, candidate)
            break
    return registered


def resolve_report_fonts() -> list[str]:
    """真正可用的字体链：按请求顺序，未安装的跳过，最后兜底 DejaVu Sans。"""
    _register_missing_font_files()
    installed = installed_font_names()
    chain: list[str] = []
    for name in requested_report_fonts():
        if name in installed and name not in chain:
            chain.append(name)
    if "DejaVu Sans" in installed and "DejaVu Sans" not in chain:
        chain.append("DejaVu Sans")
    return chain or ["DejaVu Sans"]


def configure_report_fonts() -> dict:
    """渲染前配置 matplotlib：中文字体链 + 负号用 ASCII ``-``。

    QuantStats import 时会把 ``font.sans-serif`` 排成 Arial 优先：中文一律缺字形，
    图表就是方块乱码。这里把已安装的中文字体排到最前，并把负号改回 ASCII
    （U+2212 在很多字体里同样是方块）。只改字体，不改任何文案与数值。
    """
    chain = resolve_report_fonts()
    matplotlib.rcParams["font.family"] = "sans-serif"
    matplotlib.rcParams["font.sans-serif"] = chain
    matplotlib.rcParams["axes.unicode_minus"] = False
    return {
        "sans_serif": list(chain),
        "font_family": "sans-serif",
        "unicode_minus": False,
        "primary": chain[0],
        "has_cjk": any(is_cjk_font_name(name) for name in chain),
    }


def _chart_fontname_scope(font_name: str):
    """临时替换 QuantStats 绘图函数里写死的 ``fontname="Arial"`` 默认值。

    QuantStats 的绘图默认值分两层：``_plotting.core`` 与对外 API ``_plotting.wrappers``，
    且多为 **keyword-only** 参数（默认值在 ``__kwdefaults__`` 而不是 ``__defaults__``）。
    这些函数用 ``ax.set_title(..., fontname=fontname)`` 显式指定字体，rcParams 管不到它们；
    不改这里，图里的标题/坐标轴/图例仍会走 Arial，中文就落到 last-resort 兜底字体（方块）。
    作用域内替换、退出时还原，不长期改动第三方模块。
    """

    @contextlib.contextmanager
    def _scope():
        try:
            from quantstats._plotting import core as qs_core
            from quantstats._plotting import wrappers as qs_wrappers
        except ImportError:  # pragma: no cover - quantstats 未安装
            yield
            return

        patched: list[tuple] = []
        for module in (qs_core, qs_wrappers):
            for func in list(vars(module).values()):
                code = getattr(func, "__code__", None)
                if code is None:
                    continue
                arg_names = code.co_varnames[: code.co_argcount]
                kwonly_names = code.co_varnames[code.co_argcount: code.co_argcount + code.co_kwonlyargcount]

                for attr, names in (("__defaults__", arg_names), ("__kwdefaults__", kwonly_names)):
                    defaults = getattr(func, attr, None)
                    if not defaults:
                        continue
                    if attr == "__defaults__":
                        # __defaults__ 对齐的是「最后 len(defaults) 个位置参数」
                        offset = len(arg_names) - len(defaults)
                        slots = [(index, offset + index, value) for index, value in enumerate(defaults)]
                    else:
                        slots = [(key, names.index(key), value) for key, value in defaults.items() if key in names]

                    new_defaults = dict(defaults) if isinstance(defaults, dict) else list(defaults)
                    changed = False
                    for slot, name_index, default in slots:
                        if default == "Arial" and 0 <= name_index < len(names) and names[name_index] == "fontname":
                            new_defaults[slot] = font_name
                            changed = True
                    if changed:
                        setattr(func, attr, type(defaults)(new_defaults))
                        patched.append((func, attr, defaults))
        try:
            yield
        finally:
            for func, attr, defaults in reversed(patched):
                setattr(func, attr, defaults)

    return _scope()


def chart_font_signature(html: str) -> dict[str, int]:
    """报告图表实际使用的字体（从内嵌字形子集里读）。

    乱码判别式：中文字体缺席 + 出现 ``LastResortHE``（matplotlib 兜底字体）
    就说明中文是"最后一搏"凑出来的 —— 肉眼看到的正是方块。
    """
    signature: dict[str, int] = {}
    for name in _CHART_FONT_ID_RE.findall(html or ""):
        signature[name] = signature.get(name, 0) + 1
    return signature



def _prepare_series(
    ls_returns: pd.Series,
    benchmark_returns: pd.Series | None = None,
) -> tuple[pd.Series, pd.Series | None]:
    """Normalize return/benchmark series and align benchmark to return dates.

    渲染与指标提取必须走同一份对齐后的序列，否则 HTML 里的数字和接口返回的
    metrics 会不一致。
    """
    returns = ls_returns.sort_index().copy()
    returns.index = pd.to_datetime(returns.index).normalize()
    returns.name = "Strategy"

    if benchmark_returns is None:
        return returns, None

    benchmark_returns = benchmark_returns.copy()
    benchmark_returns.index = pd.to_datetime(benchmark_returns.index).normalize()
    benchmark_returns = benchmark_returns.sort_index()
    # Align benchmark to returns dates
    bm_aligned = benchmark_returns.reindex(returns.index, method="ffill")
    valid = ~bm_aligned.isna()
    if valid.sum() < 2:
        logger.warning("Insufficient benchmark overlap, generating report without benchmark")
        return returns, None
    return returns[valid], bm_aligned[valid]


# ---- T23(P3)：净值 / 回撤幅度 / 超额指标（计划 v2 §7）-----------------------
#
# 三条曲线各自独立，缺一就看不出「赚的是 alpha 还是风格 beta」：
#   ① Top 组多头净值绝对回撤 = 已有的 max_drawdown（负数，展示项，永不进评级）
#   ② 相对基准的超额净值回撤 = excess_max_drawdown（正数幅度）
#   ③ 多空组合（Top − Bottom）净值回撤 = ls_max_drawdown（正数幅度）
# 三档**只展示、不进评分**：drawdown_policy.gate 为空 ⇒ compute_factor_score 完全不读它们。


def nav_from_returns(returns: pd.Series) -> pd.Series:
    """日收益 → 净值（首日之前为 1.0，逐日复利）。回撤必须建立在净值上。"""
    return (1.0 + pd.Series(returns, dtype="float64")).cumprod()


def _align_series_to(series: pd.Series | None, index: pd.DatetimeIndex) -> pd.Series | None:
    """把一条序列（净值这类**水平值**）对齐到目标交易日：ffill 后只留有效点。"""
    if series is None or len(index) == 0:
        return None
    aligned = pd.Series(series, dtype="float64").sort_index()
    aligned = aligned.reindex(index, method="ffill").dropna()
    return aligned if len(aligned) > 1 else None


def _drawdown_magnitude(nav: pd.Series) -> float:
    """净值序列的最大回撤，返回**正数幅度**（0.20 = 跌了两成）。

    判据 `nav/nav.cummax() - 1`：先复利成净值再取峰谷，不先把首日归一化（归一化会把峰谷
    日期算错，见 evaluation-scoring 参考）。初始资金 1.0 也计入峰候选 —— 这与既有
    `max_drawdown`（quantstats 把「没建仓」当作最高点）一致，所以没给多空序列时本函数
    就是 |max_drawdown|；只跌不涨的第一段同样算回撤。空序列 → 0.0。
    """
    if nav is None or len(nav) == 0:
        return 0.0
    values = pd.concat([pd.Series([1.0]), pd.Series(nav, dtype="float64")], ignore_index=True)
    peak = values.cummax()
    dd = (values - peak) / peak
    return float(max(0.0, -float(dd.min())))


def _annualized_excess_stats(
    strategy_returns: pd.Series,
    benchmark_returns: pd.Series,
    periods_per_year: int,
) -> tuple[float, float]:
    """日频超额收益 → ``(information_ratio, tracking_error)``（年化）。

    tracking_error = std(日超额, ddof=1) × √periods；
    information_ratio = 年化超额收益 / tracking_error（TE=0 时无定义 → 0.0）。
    不减无风险利率：这里量的是「跟住基准」的能力，不是夏普。
    """
    excess = pd.Series(strategy_returns, dtype="float64") - pd.Series(benchmark_returns, dtype="float64")
    excess = excess.dropna()
    if len(excess) < 2:
        return 0.0, 0.0
    std = float(excess.std(ddof=1))
    if not (std > 0):
        return 0.0, 0.0
    tracking_error = std * float((periods_per_year) ** 0.5)
    annualized_excess = float(excess.mean()) * float(periods_per_year)
    return annualized_excess / tracking_error, tracking_error


def compute_report_metrics(
    ls_returns: pd.Series,
    benchmark_returns: pd.Series | None = None,
    periods_per_year: int = 252,
    ls_series: pd.Series | None = None,
    benchmark_nav: pd.Series | None = None,
    risk_free: float = 0.03,
) -> dict:
    """Extract key metrics only (纯计算，约几毫秒)，不渲染 HTML。

    任务完成时先返回指标/评分，HTML 报告由调用方异步渲染。
    与 generate_report()["metrics"] 数值口径完全一致。

    Args:
        ls_returns: 主策略日收益序列（回测侧传的是 **Top 组净值** 的日收益）。
        benchmark_returns: 基准日收益（None ⇒ 超额类指标为 None）。
        periods_per_year: 年化周期数（口径来自 EvalProfile.report_metrics）。
        ls_series: 可选的**多空组合（Top − Bottom）**日收益；给了才算真正的多空回撤，
            没给则退化成主序列自身的回撤（数值上等于 |max_drawdown|）。
        benchmark_nav: 可选的基准**净值**（水平值，backtest.py 附在结果里的那一份）；
            没给则由 benchmark_returns 复利出来。两条都在，优先用传入的净值。
        risk_free: 年化无风险利率，默认 0.03；HTTP/MCP/迭代必须传
            ``profile.report_metrics.risk_free``，否则报告 Sharpe 与评分 Sharpe 会不一致。

    旧字段（total_return/cagr/sharpe/sortino/volatility/max_drawdown/win_rate/
    profit_factor/benchmark_total_return/benchmark_cagr）的名称与数值一律不变，
    新指标独立命名（tests/test_report_drawdown_ir.py 锁这条）。
    """
    import quantstats as qs

    returns, benchmark_returns = _prepare_series(ls_returns, benchmark_returns)

    metrics: dict[str, float | None] = {
        "total_return": float(qs.stats.comp(returns)),
        "cagr": float(qs.stats.cagr(returns, periods=periods_per_year)),
        "sharpe": float(qs.stats.sharpe(returns, rf=risk_free, periods=periods_per_year)),
        "sortino": float(qs.stats.sortino(returns, rf=risk_free, periods=periods_per_year)),
        "max_drawdown": float(qs.stats.max_drawdown(returns)),
        "volatility": float(qs.stats.volatility(returns, periods=periods_per_year)),
        "win_rate": float(qs.stats.win_rate(returns)),
        "profit_factor": float(qs.stats.profit_factor(returns)),
    }

    if benchmark_returns is not None:
        metrics["benchmark_total_return"] = float(qs.stats.comp(benchmark_returns))
        metrics["benchmark_cagr"] = float(qs.stats.cagr(benchmark_returns, periods=periods_per_year))

    # --- T23(P3) 三档回撤 / IR / TE：只展示，不进评分（gate 为空）-----------
    # 对齐口径与上面完全同一份 _prepare_series 结果，避免「报告里的数字与接口不一致」。
    ls_for_drawdown = _align_series_to(ls_series, returns.index)
    if ls_for_drawdown is None:
        ls_for_drawdown = returns
    metrics["ls_max_drawdown"] = _drawdown_magnitude(nav_from_returns(ls_for_drawdown))

    if benchmark_returns is not None:
        benchmark_nav_aligned = _align_series_to(benchmark_nav, returns.index)
        if benchmark_nav_aligned is None:
            benchmark_nav_aligned = nav_from_returns(benchmark_returns)
        strategy_nav = nav_from_returns(returns)
        # 超额净值 = 策略净值 / 基准净值（不是「收益相减再复利」，逐日相除才是相对净值）
        metrics["excess_max_drawdown"] = _drawdown_magnitude(strategy_nav / benchmark_nav_aligned)
        metrics["information_ratio"], metrics["tracking_error"] = _annualized_excess_stats(
            returns, benchmark_returns, periods_per_year
        )
    else:
        metrics["excess_max_drawdown"] = None
        metrics["information_ratio"] = None
        metrics["tracking_error"] = None

    return metrics


def render_report_html(
    ls_returns: pd.Series,
    benchmark_returns: pd.Series | None = None,
    title: str | None = None,
    output_dir: str | None = None,
    periods_per_year: int = 252,
    lang: str | None = None,
    title_kind: str = "long_short",
    risk_free: float = 0.03,
) -> str:
    """Render the QuantStats HTML report only and return its path.

    HTML 渲染（含图表，约 2-4s）是报告流程里唯一慢的部分，适合放到后台线程。

    Args:
        title: 显式标题；不传则按 ``title_kind`` + ``lang`` 取（report_i18n.report_title）。
        lang: ``zh``（缺省）或 ``en``。zh 本地化标题/章节/指标名，en 原文不动。
        title_kind: long_short / top_group / composite。
        risk_free: 年化无风险利率，必须与 ``compute_report_metrics`` 一致。
    """
    import quantstats as qs
    # quantstats 的绘图模块在 import 时会把 rcParams 改成 Arial 优先（seaborn 主题同源），
    # 所以必须先让它 import，再配置我们的中文字体链——顺序反了就会被它覆盖回去。
    from quantstats._plotting import core as _qs_plot_core  # noqa: F401

    lang = normalize_lang(lang)
    title = title or report_title(title_kind, lang)
    strategy_name, benchmark_name = report_series_names(lang)

    output_dir = Path(output_dir) if output_dir else (_PROJECT_ROOT / "reports")
    output_dir.mkdir(parents=True, exist_ok=True)

    returns, benchmark_returns = _prepare_series(ls_returns, benchmark_returns)
    if lang == "zh":
        # 图表/表格里两条系列名也走中文（这正是必须修好中文字体的地方）
        returns.name = strategy_name
        if benchmark_returns is not None:
            benchmark_returns.name = benchmark_name

    timestamp = pd.Timestamp.now().strftime("%Y%m%d_%H%M%S")
    report_path = str(output_dir / f"backtest_report_{timestamp}.html")

    fonts = configure_report_fonts()
    if not fonts["has_cjk"]:
        logger.warning("未找到中文字体，报告图表里的中文可能显示为方块: %s", fonts["sans_serif"])

    with _chart_fontname_scope(fonts["primary"]):
        kwargs = {}
        if benchmark_returns is not None:
            kwargs["benchmark_title"] = benchmark_name
        qs.reports.html(
            returns,
            benchmark=benchmark_returns,
            output=report_path,
            title=title,
            rf=risk_free,
            match_dates=False,
            periods_per_year=periods_per_year,
            strategy_title=strategy_name,
            **kwargs,
        )

    # Patch QuantStats HTML: fix layout for iframe embedding + 按语言本地化文案
    _patch_report_css(report_path)
    _localize_report_file(report_path, lang)

    logger.info("Report saved: %s (lang=%s, chart_font=%s)", report_path, lang, fonts["primary"])
    return report_path


def generate_report(
    ls_returns: pd.Series,
    benchmark_returns: pd.Series | None = None,
    title: str | None = None,
    output_dir: str | None = None,
    periods_per_year: int = 252,
    lang: str | None = None,
    title_kind: str = "long_short",
    ls_series: pd.Series | None = None,
    benchmark_nav: pd.Series | None = None,
    risk_free: float = 0.03,
) -> dict:
    """Generate QuantStats HTML report and extract key metrics.

    Args:
        ls_returns: Daily long-short return series indexed by date.
        benchmark_returns: Optional benchmark daily returns for comparison.
        title: Report title（None → 按 title_kind + lang 生成）。
        output_dir: Directory for HTML output. Defaults to <project>/reports.
        lang: 报告语言，zh（默认）或 en。
        ls_series / benchmark_nav: 见 compute_report_metrics（T23 三档回撤的可选输入）。
        risk_free: 年化无风险利率，必须与 compute_report_metrics 一致。

    Returns:
        Dict with report_path and metrics.
    """
    report_path = render_report_html(
        ls_returns,
        benchmark_returns=benchmark_returns,
        title=title,
        output_dir=output_dir,
        periods_per_year=periods_per_year,
        lang=lang,
        title_kind=title_kind,
        risk_free=risk_free,
    )
    metrics = compute_report_metrics(
        ls_returns, benchmark_returns, periods_per_year,
        ls_series=ls_series, benchmark_nav=benchmark_nav, risk_free=risk_free,
    )
    return {"report_path": report_path, "metrics": metrics}


_CSS_PATCH = """
<style>
/* QuantGPT: fix layout for iframe embedding */
body { margin: 15px !important; }
.container { max-width: 100% !important; display: flex; flex-wrap: wrap; gap: 0; }
.container > h1, .container > h4, .container > hr { width: 100%; flex-shrink: 0; }
#left { float: none !important; width: 62% !important; min-width: 0; margin-right: 0 !important; margin-top: -1.2rem; }
#right { float: none !important; width: 36% !important; min-width: 280px; }
#left svg { width: 100% !important; height: auto !important; }
@media (max-width: 700px) {
    #left, #right { width: 100% !important; }
}
</style>
"""


def _patch_report_css(report_path: str) -> None:
    """Inject responsive CSS into QuantStats HTML report for iframe display."""
    try:
        path = Path(report_path)
        html = path.read_text(encoding="utf-8")
        # Insert our CSS right before </head>
        if "</head>" in html:
            html = html.replace("</head>", _CSS_PATCH + "</head>", 1)
            path.write_text(html, encoding="utf-8")
    except Exception as e:
        logger.warning(f"Failed to patch report CSS: {e}")


def _localize_report_file(report_path: str, lang: str) -> None:
    """按语言改写已写出的报告 HTML。en 原样返回（不产生任何写入）。"""
    if normalize_lang(lang) != "zh":
        return
    try:
        path = Path(report_path)
        html = path.read_text(encoding="utf-8")
        localized = localize_report_html(html, lang)
        if localized != html:
            path.write_text(localized, encoding="utf-8")
    except Exception as e:
        logger.warning(f"Failed to localize report: {e}")
