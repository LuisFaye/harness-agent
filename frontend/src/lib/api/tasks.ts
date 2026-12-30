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
  assigned_member: nullableString.optional(),
  deliverable: z.string().optional(),
  blocked_by: z.array(z.string()).optional(),
  updated_at: z.string().default(""),
});

export const taskMemberToolCallSchema = z.object({
  tool_call_id: z.string(),
  tool_name: z.string(),
  status: z.string(),
  summary: z.string().default(""),
  started_at: nullableString.optional(),
  finished_at: nullableString.optional(),
  evidence_refs: z.array(z.string()).default([]),
  error_message: nullableString.optional(),
});

export const taskMemberSummarySchema = z.object({
  member_run_id: z.string(),
  member_instance_id: z.string(),
  step_id: z.string().default(""),
  profile_id: z.string().default("document"),
  profile_revision: z.number().int().default(1),
  role: z.string().default("document"),
  display_name: z.string(),
  attempt_no: z.number().int().default(1),
  parent_framework_run_id: nullableString.optional(),
  framework_task_id: nullableString.optional(),
  scope_summary: z.string().default(""),
  bound_file_ids: z.array(z.string()).default([]),
  state: z.string(),
  started_at: nullableString.optional(),
  finished_at: nullableString.optional(),
  tool_call_count: z.number().int().nonnegative().default(0),
  latest_tool: taskMemberToolCallSchema.nullish(),
  finding_count: z.number().int().nonnegative().default(0),
  evidence_refs: z.array(z.string()).default([]),
  missing: z.array(z.string()).default([]),
  usage: z.record(z.string(), z.unknown()).nullish(),
  model_id: nullableString.optional(),
  error_message: nullableString.optional(),
  cancel_requested: z.boolean().default(false),
  plan_version: z.number().int().default(1),
  updated_at: z.string().default(""),
});

export const taskEvidenceEntrySchema = z.object({
  evidence_id: z.string(),
  file_id: nullableString.optional(),
  file_version: nullableString.optional(),
  filename: nullableString.optional(),
  locator: nullableString.optional(),
  snippet: nullableString.optional(),
});

export const taskMemberDetailSchema = z.object({
  task_id: z.string(),
  plan_version: z.number().int().default(1),
  member_run_id: z.string(),
  member_instance_id: z.string(),
  step_id: z.string().default(""),
  profile_id: z.string().default("document"),
  profile_revision: z.number().int().default(1),
  role: z.string().default("document"),
  display_name: z.string(),
  attempt_no: z.number().int().default(1),
  parent_framework_run_id: nullableString.optional(),
  framework_task_id: nullableString.optional(),
  scope_summary: z.string().default(""),
  bound_file_ids: z.array(z.string()).default([]),
  state: z.string(),
  started_at: nullableString.optional(),
  finished_at: nullableString.optional(),
  tool_calls: z.array(taskMemberToolCallSchema).default([]),
  findings: z.array(z.record(z.string(), z.unknown())).default([]),
  evidence_refs: z.array(z.string()).default([]),
  evidences: z.array(taskEvidenceEntrySchema).default([]),
  missing: z.array(z.string()).default([]),
  usage: z.record(z.string(), z.unknown()).nullish(),
  model_id: nullableString.optional(),
  error_message: nullableString.optional(),
  cancel_requested: z.boolean().default(false),
  can_cancel: z.boolean().default(false),
});

export const taskInstructionSchema = z.object({
  instruction_id: z.string(),
  client_request_id: z.string(),
  kind: z.string(),
  content: z.string(),
  plan_version: z.number().int().default(1),
  applied_at_step: nullableString.optional(),
  status: z.enum(["pending", "running", "applied", "failed", "cancelled"]),
  answer: z.string().nullish(),
  created_at: z.string().default(""),
});

export const taskConfirmationSchema = z.object({
  confirmation_id: z.string(),
  step_id: z.string(),
  target: z.string(),
  args_hash: z.string(),
  auth_scope: z.string(),
  summary: z.string(),
  plan_version: z.number().int().default(1),
  status: z.enum(["pending", "confirmed", "rejected", "invalidated"]),
  consumed_at: nullableString.optional(),
  created_at: z.string().default(""),
});

export const taskRecordSchema = z.object({
  task_id: z.string(),
  user_id: z.string(),
  session_id: z.string(),
  original_goal: z.string(),
  can_resume: z.boolean().optional(),
  attachment_ids: z.array(z.string()).optional(),
  project_id: z.string().nullish(),
  pause_requested: z.boolean().optional(),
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
  confirmations: z.array(taskConfirmationSchema).optional(),
  execution_kind: z.string().optional(),
  team_mode: nullableString.optional(),
  route_reason: nullableString.optional(),
  allowed_actions: z.array(z.string()).optional(),
  member_runs: z.array(taskMemberSummarySchema).optional(),
  verified_step_count: z.number().int().nonnegative().optional(),
  required_step_count: z.number().int().nonnegative().optional(),
  deliverable_ids: z.array(z.string()).optional(),
  message_run_id: nullableString.optional(),
  blocker: nullableString.optional(),
  next_action: nullableString.optional(),
  updated_at: z.string().default(""),
});

export const taskMemberDetailResponseSchema = z.object({
  member: taskMemberDetailSchema,
});

export const taskMemberCancelResponseSchema = z.object({
  member: taskMemberDetailSchema,
  affected_downstream_steps: z.array(z.string()).default([]),
  task: taskRecordSchema,
});

export const taskSingleResponseSchema = z.object({
  task: taskRecordSchema,
});

export const taskConfirmationDecisionResponseSchema = z.object({
  ticket: taskConfirmationSchema,
  consumed: z.boolean(),
  task: taskRecordSchema,
});

export const taskListResponseSchema = z.object({
  items: z.array(taskRecordSchema),
  total: z.number().int().nonnegative(),
});

export type TaskStepRecord = z.infer<typeof taskStepSchema>;
export type TaskMemberSummary = z.infer<typeof taskMemberSummarySchema>;
export type TaskMemberDetail = z.infer<typeof taskMemberDetailSchema>;
export type TaskInstructionRecord = z.infer<typeof taskInstructionSchema>;
export type TaskConfirmationRecord = z.infer<typeof taskConfirmationSchema>;
export type TaskRecord = z.infer<typeof taskRecordSchema>;

export function getTaskMemberDetail(taskId: string, memberRunId: string) {
  return requestJson(
    `/tasks/${encodeURIComponent(taskId)}/members/${encodeURIComponent(memberRunId)}`,
    taskMemberDetailResponseSchema,
  );
}

export function cancelTaskMember(taskId: string, memberRunId: string, reason = "用户取消该成员分支") {
  return requestJson(
    `/tasks/${encodeURIComponent(taskId)}/members/${encodeURIComponent(memberRunId)}/cancel`,
    taskMemberCancelResponseSchema,
    {
      method: "POST",
      body: JSON.stringify({ reason, impact_acknowledged: true }),
    },
  );
}

export function listSessionTasks(sessionId: string) {
  return requestJson(`/tasks?session_id=${encodeURIComponent(sessionId)}`, taskListResponseSchema);
}

export function pauseTask(taskId: string) {
  return requestJson(`/tasks/${encodeURIComponent(taskId)}/pause`, taskSingleResponseSchema, { method: "POST" });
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

export function decideTaskConfirmation(taskId: string, confirmationId: string, approved: boolean) {
  return requestJson(
    `/tasks/${encodeURIComponent(taskId)}/confirmations/${encodeURIComponent(confirmationId)}`,
    taskConfirmationDecisionResponseSchema,
    {
      method: "POST",
      body: JSON.stringify({ approved }),
    },
  );
}
