export function taskPerformance(result?: {
  metrics?: { sharpe?: number; cagr?: number };
  backtest_summary?: { strategy_kind?: string; long_short_sharpe?: number; long_short_annual?: number };
} | null) {
  const summary = result?.backtest_summary;
  const top = summary?.strategy_kind === "top_group" ? result?.metrics : undefined;
  return {
    topSharpe: top?.sharpe,
    topAnnual: top?.cagr,
    longShortSharpe: summary?.long_short_sharpe,
    longShortAnnual: summary?.long_short_annual,
  };
}
