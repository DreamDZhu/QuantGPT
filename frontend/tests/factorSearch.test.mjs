import assert from "node:assert/strict";
import test from "node:test";
import { matchesSavedFactor } from "../src/utils/factorSearch.ts";

test("picker search matches partial name, expression and tags case-insensitively", () => {
  const factor = { name: "Momentum 20", expression: "rank(close)", tags: ["TrendTest"] };
  for (const query of [" MENTum ", "ank(cl", "endte", ""]) assert.ok(matchesSavedFactor(factor, query));
  assert.equal(matchesSavedFactor(factor, "reversal"), false);
});
