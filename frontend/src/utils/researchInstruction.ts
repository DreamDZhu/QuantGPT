type InstructionLabel = "task_instruction_expression_only" | "task_instruction_unrecorded";

export function researchInstruction(
  task: { params?: unknown; result?: { llm?: { prompt?: string } } | null },
  label: (key: InstructionLabel) => string = (key) => key,
): string {
  const params = task.params as Record<string, unknown> | undefined;
  for (const input of [params?.research_instruction, params?.prompt, task.result?.llm?.prompt]) {
    if (typeof input === "string" && input.trim()) return input;
  }
  return label(params?.source === "mcp" && typeof params.expression_original === "string"
    ? "task_instruction_expression_only" : "task_instruction_unrecorded");
}
