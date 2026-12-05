"""Report generation + metrics extraction — QuantGPT
Copyright (c) 2026 Miasyster. Licensed under the MIT License.
https://github.com/Miasyster/QuantGPT
"""

import logging

import matplotlib

matplotlib.use("Agg")  # non-interactive backend, must be before any pyplot import
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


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
    title: str = "Factor Long-Short Backtest",
    output_dir: str | None = None,
    periods_per_year: int = 252,
) -> str:
    """Render the QuantStats HTML report only and return its path.

    HTML 渲染（含图表，约 2-4s）是报告流程里唯一慢的部分，适合放到后台线程。
    """
    import quantstats as qs

    output_dir = Path(output_dir) if output_dir else (_PROJECT_ROOT / "reports")
    output_dir.mkdir(parents=True, exist_ok=True)

    returns, benchmark_returns = _prepare_series(ls_returns, benchmark_returns)

    timestamp = pd.Timestamp.now().strftime("%Y%m%d_%H%M%S")
    report_path = str(output_dir / f"backtest_report_{timestamp}.html")

    qs.reports.html(
        returns,
        benchmark=benchmark_returns,
        output=report_path,
        title=title,
        rf=0.03,
        match_dates=False,
        periods_per_year=periods_per_year,
    )

    # Patch QuantStats HTML: fix layout for iframe embedding
    _patch_report_css(report_path)

    logger.info(f"Report saved: {report_path}")
    return report_path


def generate_report(
    ls_returns: pd.Series,
    benchmark_returns: pd.Series | None = None,
    title: str = "Factor Long-Short Backtest",
    output_dir: str | None = None,
    periods_per_year: int = 252,
) -> dict:
    """Generate QuantStats HTML report and extract key metrics.

    Args:
        ls_returns: Daily long-short return series indexed by date.
        benchmark_returns: Optional benchmark daily returns for comparison.
        title: Report title.
        output_dir: Directory for HTML output. Defaults to <project>/reports.

    Returns:
        Dict with report_path and metrics.
    """
    report_path = render_report_html(
        ls_returns,
        benchmark_returns=benchmark_returns,
        title=title,
        output_dir=output_dir,
        periods_per_year=periods_per_year,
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
