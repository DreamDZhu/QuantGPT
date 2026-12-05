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


def compute_report_metrics(
    ls_returns: pd.Series,
    benchmark_returns: pd.Series | None = None,
    periods_per_year: int = 252,
) -> dict:
    """Extract key metrics only (纯计算，约几毫秒)，不渲染 HTML。

    任务完成时先返回指标/评分，HTML 报告由调用方异步渲染。
    与 generate_report()["metrics"] 数值口径完全一致。
    """
    import quantstats as qs

    returns, benchmark_returns = _prepare_series(ls_returns, benchmark_returns)

    metrics = {
        "total_return": float(qs.stats.comp(returns)),
        "cagr": float(qs.stats.cagr(returns, periods=periods_per_year)),
        "sharpe": float(qs.stats.sharpe(returns, rf=0.03, periods=periods_per_year)),
        "sortino": float(qs.stats.sortino(returns, rf=0.03, periods=periods_per_year)),
        "max_drawdown": float(qs.stats.max_drawdown(returns)),
        "volatility": float(qs.stats.volatility(returns, periods=periods_per_year)),
        "win_rate": float(qs.stats.win_rate(returns)),
        "profit_factor": float(qs.stats.profit_factor(returns)),
    }

    if benchmark_returns is not None:
        metrics["benchmark_total_return"] = float(qs.stats.comp(benchmark_returns))
        metrics["benchmark_cagr"] = float(qs.stats.cagr(benchmark_returns, periods=periods_per_year))

    return metrics


def render_report_html(
    ls_returns: pd.Series,
    benchmark_returns: pd.Series | None = None,
    title: str | None = None,
    output_dir: str | None = None,
    periods_per_year: int = 252,
    lang: str | None = None,
    title_kind: str = "long_short",
) -> str:
    """Render the QuantStats HTML report only and return its path.

    HTML 渲染（含图表，约 2-4s）是报告流程里唯一慢的部分，适合放到后台线程。

    Args:
        title: 显式标题；不传则按 ``title_kind`` + ``lang`` 取（report_i18n.report_title）。
        lang: ``zh``（缺省）或 ``en``。zh 本地化标题/章节/指标名，en 原文不动。
        title_kind: long_short / top_group / composite。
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
            rf=0.03,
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
) -> dict:
    """Generate QuantStats HTML report and extract key metrics.

    Args:
        ls_returns: Daily long-short return series indexed by date.
        benchmark_returns: Optional benchmark daily returns for comparison.
        title: Report title（None → 按 title_kind + lang 生成）。
        output_dir: Directory for HTML output. Defaults to <project>/reports.
        lang: 报告语言，zh（默认）或 en。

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
    )
    metrics = compute_report_metrics(ls_returns, benchmark_returns, periods_per_year)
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
