import assert from "node:assert/strict";
import test from "node:test";
import { EMPTY_REPORT_FILTERS, reportFilterQuerySuffix } from "../src/api/taskFilters.ts";

test("diagnostic metrics send only lower bounds, retaining zero and negative values", () => {
  const query = reportFilterQuerySuffix({
    ...EMPTY_REPORT_FILTERS, minLsSharpe: "0", minLsAnnualPct: "-10",
    minIc: "-0.02", minIcIr: "0", maxLsSharpe: "3",
    maxLsAnnualPct: "30", maxIc: "1", maxIcIr: "1", maxTurnoverPct: "50",
  });
  assert.equal(query, "&min_ls_sharpe=0&min_ls_annual=-0.1&min_ic=-0.02&min_ic_ir=0&max_turnover=0.5");
});
