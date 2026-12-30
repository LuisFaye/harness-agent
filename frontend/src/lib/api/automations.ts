import { requestJson } from "./client";
import { z } from "zod";

export const scheduleRuleSchema = z.object({
  kind: z.string(),
  timezone: z.string(),
  hour: z.number(),
  minute: z.number(),
  weekday: z.number().nullable().optional(),
  day_of_month: z.number().nullable().optional(),
  run_at_local: z.string().nullable().optional(),
  event_type: z.string().nullable().optional(),
  catchup_policy: z.string().optional(),
});

export const triggerPreviewItemSchema = z.object({
  utc: z.string(),
  local: z.string(),
  timezone: z.string(),
});

export const previewScheduleResponseSchema = z.object({
  prompt: z.string(),
  goal: z.string(),
  rule: scheduleRuleSchema,
  timezone: z.string(),
  next_runs: z.array(triggerPreviewItemSchema),
});

export const automationDeliverySchema = z.object({
  delivery_id: z.string(),
  plan_id: z.string(),
  trigger_key: z.string(),
  trigger_source: z.string(),
  scheduled_for_utc: z.string().nullable().optional(),
  task_id: z.string().nullable().optional(),
  confirmation_id: z.string().nullish(),
  status: z.string(),
  summary: z.string().default(""),
  error_message: z.string().nullable().optional(),
  artifact_id: z.string().nullable().optional(),
  diff_summary: z.string().nullable().optional(),
  notified: z.boolean().optional(),
  created_at: z.string(),
  finished_at: z.string().nullable().optional(),
});

export const automationPlanSchema = z.object({
  plan_id: z.string(),
  user_id: z.string(),
  name: z.string(),
  project_id: z.string().nullable().optional(),
  template: z.object({
    template_id: z.string(),
    name: z.string(),
    goal: z.string(),
    requires_confirmation: z.boolean().optional(),
  }),
  rule: scheduleRuleSchema,
  status: z.string(),
  notify_policy: z.string(),
  next_run_at_utc: z.string().nullable().optional(),
  last_result_summary: z.string().nullable().optional(),
  last_error: z.string().nullable().optional(),
  deliveries: z.array(automationDeliverySchema).default([]),
  next_runs_preview: z.array(triggerPreviewItemSchema).optional(),
  updated_at: z.string(),
});

export const automationListResponseSchema = z.object({
  items: z.array(automationPlanSchema),
  total: z.number(),
});

export const automationNotificationSchema = z.object({
  notification_id: z.string(),
  user_id: z.string(),
  plan_id: z.string(),
  plan_name: z.string(),
  delivery_id: z.string(),
  task_id: z.string().nullable().optional(),
  status: z.string(),
  title: z.string(),
  summary: z.string(),
  diff_summary: z.string().nullable().optional(),
  error_message: z.string().nullable().optional(),
  current_artifact_id: z.string().nullable().optional(),
  previous_artifact_id: z.string().nullable().optional(),
  read: z.boolean(),
  result_verification: z.string().optional(),
  result_verification_label: z.string().nullable().optional(),
  created_at: z.string(),
});

export const automationNotificationListSchema = z.object({
  items: z.array(automationNotificationSchema),
  total: z.number(),
});

export const automationHealthSchema = z.object({
  scope: z.string().optional(),
  scheduler_backend: z.string(),
  agno_scheduler_status: z.string(),
  executor_ready: z.boolean().optional(),
  scheduled_execution_enabled: z.boolean().optional(),
  total_plans: z.number(),
  enabled_plans: z.number(),
  paused_plans: z.number(),
  due_backlog: z.number(),
  verified_completed_deliveries: z.number().optional(),
  unverified_legacy_deliveries: z.number().optional(),
  worker_heartbeat: z.string(),
  checked_at_utc: z.string(),
  recent_failures: z.array(
    z.object({
      plan_id: z.string(),
      plan_name: z.string(),
      delivery_id: z.string(),
      task_id: z.string().nullish(),
      confirmation_id: z.string().nullish(),
      status: z.string(),
      error_message: z.string().nullable().optional(),
      created_at: z.string(),
    }),
  ),
});

export type PreviewScheduleResponse = z.infer<typeof previewScheduleResponseSchema>;
export type AutomationPlan = z.infer<typeof automationPlanSchema>;
export type AutomationNotification = z.infer<typeof automationNotificationSchema>;
export type AutomationHealth = z.infer<typeof automationHealthSchema>;

export function previewAutomationSchedule(prompt: string, timezone = "Asia/Shanghai") {
  return requestJson("/automations/preview", previewScheduleResponseSchema, {
    method: "POST",
    body: JSON.stringify({ prompt, timezone }),
  });
}

export function listAutomations(status?: string) {
  const qs = status ? `?status=${encodeURIComponent(status)}` : "";
  return requestJson(`/automations${qs}`, automationListResponseSchema);
}

export function createAutomationPlan(payload: {
  name: string;
  goal: string;
  template_id?: string;
  rule: Record<string, unknown>;
  enabled: boolean;
  notify_policy: "always" | "change_only";
  requires_confirmation: boolean;
  input_sources: string[];
}) {
  return requestJson("/automations", automationPlanSchema, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function toggleAutomationStatus(planId: string, action: "pause" | "resume") {
  return requestJson(`/automations/${encodeURIComponent(planId)}/${action}`, automationPlanSchema, {
    method: "POST",
  });
}

export function runAutomationNow(planId: string) {
  return requestJson(
    `/automations/${encodeURIComponent(planId)}/run-now`,
    z.object({
      plan_id: z.string(),
      delivery_id: z.string(),
      task_id: z.string().nullish(),
      confirmation_id: z.string().nullish(),
      status: z.string(),
      diff_summary: z.string().nullable().optional(),
      error_message: z.string().nullable().optional(),
    }),
    { method: "POST" },
  );
}

export function listAutomationNotifications(unreadOnly = false) {
  const qs = unreadOnly ? "?unread_only=true" : "";
  return requestJson(`/automations/notifications${qs}`, automationNotificationListSchema);
}

export function markNotificationRead(notificationId: string) {
  return requestJson(
    `/automations/notifications/${encodeURIComponent(notificationId)}/read`,
    automationNotificationSchema,
    { method: "POST" },
  );
}

export function openNotificationArtifact(notificationId: string, which: "current" | "previous" = "current") {
  return requestJson(
    `/automations/notifications/${encodeURIComponent(notificationId)}/artifact?which=${which}`,
    z.object({
      notification_id: z.string(),
      which: z.string(),
      artifact_id: z.string(),
      authorized: z.boolean(),
    }),
  );
}

export function getAutomationHealth() {
  return requestJson("/automations/health", automationHealthSchema);
}
