import assert from "node:assert/strict";
import test from "node:test";
import { researchInstruction } from "../src/utils/researchInstruction.ts";

test("displays the archived instruction, not the executed expression", () => {
  assert.equal(researchInstruction({ expression: "rank(close)", params: { research_instruction: "Compare price factors" } }), "Compare price factors");
  assert.equal(researchInstruction({ params: { prompt: "Legacy prompt" } }), "Legacy prompt");
});

test("distinguishes an expression-only submission from missing history", () => {
  assert.equal(researchInstruction({ params: { source: "mcp", expression_original: "rank(close)" } }), "task_instruction_expression_only");
  assert.equal(researchInstruction({ expression: "rank(close)" }), "task_instruction_unrecorded");
});

test("an explicit web expression is not displayed as a research instruction", () => {
  assert.equal(researchInstruction({ params: { input_kind: "expression", prompt: "rank(close)" } }), "task_instruction_expression_only");
});
