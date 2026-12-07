import assert from "node:assert/strict";
import test from "node:test";
import { GUIDE_CHAPTERS, nextGuideChapter } from "../src/utils/guideChapters.ts";

test("each guide chapter has a distinct tab in reading order", () => {
  assert.deepEqual(GUIDE_CHAPTERS, ["manual", "agent", "expr", "batch", "trouble"]);
});
test("keyboard navigation wraps and supports Home and End", () => {
  assert.equal(nextGuideChapter("manual", "ArrowLeft"), "trouble");
  assert.equal(nextGuideChapter("trouble", "ArrowRight"), "manual");
  assert.equal(nextGuideChapter("agent", "End"), "trouble");
  assert.equal(nextGuideChapter("batch", "Home"), "manual");
  assert.equal(nextGuideChapter("batch", "Escape"), undefined);
});
