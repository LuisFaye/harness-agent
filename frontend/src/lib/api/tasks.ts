import { z } from "zod";

import { requestJson } from "./client";

const nullableString = z.string().nullable();

export const taskStepSchema = z.object({
  step_id: z.string(),
  title: z.string(),
  depends_on: z.array(z.string()).default([]),
  status: z.enum(["pending", "running", "completed", "failed", "skipped", "invalidated", "needs_verification"]),
  acceptance_criteria: z.array(z.string()).default([]),
  used_tool_calls: z.number().int().nonnegative().default(0),
  evidence_refs: z.array(z.string()).default([]),
  artifact_ids: z.array(z.string()).default([]),
  output_summary: z.string().default(""),
  error_message: nullableString.optional(),
  updated_at: z.string().default(""),
});

export const taskInstructionSchema = z.object({
  instruction_id: z.string(),
  client_request_id: z.string(),
  kind: z.string(),
  content: z.string(),
  plan_version: z.number().int().default(1),
  applied_at_step: nullableString.optional(),
  status: z.enum(["pending", "applied", "cancelled"]),
  created_at: z.string().default(""),
});

export const taskRecordSchema = z.object({
  task_id: z.string(),
  user_id: z.string(),
  session_id: z.string(),
  original_goal: z.string(),
  active_requirements: z.array(z.string()).default([]),
  plan_version: z.number().int().positive().default(1),
  plan_change_notes: z.array(z.string()).default([]),
  status: z.string(),
  budget: z.object({
    max_tool_calls: z.number().int(),
    max_duration_seconds: z.number().int(),
    max_replans: z.number().int(),
    used_tool_calls: z.number().int(),
    used_replans: z.number().int(),
    used_tokens: z.number().int(),
  }),
  steps: z.array(taskStepSchema).default([]),
  instructions: z.array(taskInstructionSchema).default([]),
  blocker: nullableString.optional(),
  next_action: nullableString.optional(),
  updated_at: z.string().default(""),
});

export const taskSingleResponseSchema = z.object({
  task: taskRecordSchema,
});

export const taskListResponseSchema = z.object({
  items: z.array(taskRecordSchema),
  total: z.number().int().nonnegative(),
});

export type TaskStepRecord = z.infer<typeof taskStepSchema>;
export type TaskInstructionRecord = z.infer<typeof taskInstructionSchema>;
export type TaskRecord = z.infer<typeof taskRecordSchema>;

export function listSessionTasks(sessionId: string) {
  return requestJson(`/tasks?session_id=${encodeURIComponent(sessionId)}`, taskListResponseSchema);
}

export function getTaskDetail(taskId: string) {
  return requestJson(`/tasks/${encodeURIComponent(taskId)}`, taskSingleResponseSchema);
}

export function submitTaskInstruction(
  taskId: string,
  payload: {
    client_request_id: string;
    kind: "amend" | "queue" | "stop_and_adjust" | "regenerate";
    content: string;
    invalidated_step_ids?: string[];
  },
) {
  return requestJson(`/tasks/${encodeURIComponent(taskId)}/instructions`, taskSingleResponseSchema, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function cancelQueuedTaskInstruction(taskId: string, instructionId: string) {
  return requestJson(
    `/tasks/${encodeURIComponent(taskId)}/instructions/${encodeURIComponent(instructionId)}`,
    taskSingleResponseSchema,
    { method: "DELETE" },
  );
}

export function retryTaskStep(taskId: string, stepId: string) {
  return requestJson(
    `/tasks/${encodeURIComponent(taskId)}/steps/${encodeURIComponent(stepId)}/retry`,
    taskSingleResponseSchema,
    { method: "POST" },
  );
}

export function cancelTask(taskId: string, reason = "用户取消任务") {
  return requestJson(`/tasks/${encodeURIComponent(taskId)}/cancel`, taskSingleResponseSchema, {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}
