import { requestJson } from "./client";
import { z } from "zod";

export const governanceDashboardSchema = z.object({
  scope: z.string(),
  scope_description: z.string().optional(),
  time_window: z.string().optional(),
  truncated: z.boolean().optional(),
  total_tasks: z.number(),
  completed_tasks: z.number(),
  completion_rate: z.number(),
  total_tokens: z.number(),
  tokens_status: z.string().optional(),
  estimated_cost_usd: z.union([z.number(), z.string()]),
  status_breakdown: z.record(z.string(), z.number()),
  failure_stage_breakdown: z.record(z.string(), z.number()),
  isolation: z.object({
    shell_git_exposed: z.boolean(),
    deployable: z.boolean(),
    os_name: z.string(),
    isolation_backend: z.string(),
    reason: z.string(),
  }),
  parallel_mode_default: z.string(),
});

export type GovernanceDashboard = z.infer<typeof governanceDashboardSchema>;

export function getGovernanceDashboard() {
  return requestJson("/governance/dashboard", governanceDashboardSchema);
}
