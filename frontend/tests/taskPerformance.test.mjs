import assert from "node:assert/strict";
import test from "node:test";
import { taskPerformance } from "../src/utils/taskPerformance.ts";

test("top long-only metrics use report data, independent of long-short inputs", () => {
  assert.deepEqual(taskPerformance({
    metrics: { sharpe: 1.23, cagr: 0.19 },
    backtest_summary: { strategy_kind: "top_group", long_short_sharpe: 0.61, long_short_annual: -0.04 },
  }), { topSharpe: 1.23, topAnnual: 0.19, longShortSharpe: 0.61, longShortAnnual: -0.04 });
});
test("legacy reports with unknown portfolio basis do not imply long-only metrics", () => {
  assert.deepEqual(taskPerformance({
    metrics: { sharpe: 0.61, cagr: -0.04 },
    backtest_summary: { long_short_sharpe: 0.61, long_short_annual: -0.04 },
  }), { topSharpe: undefined, topAnnual: undefined, longShortSharpe: 0.61, longShortAnnual: -0.04 });
});
