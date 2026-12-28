import { z } from "zod";

import { requestJson } from "./client";

export const agentProfileHistorySchema = z.object({
  revision: z.number().int().positive(),
  name: z.string(),
  role: z.string(),
  description: z.string().default(""),
  model_ref: z.string(),
  allowed_tools: z.array(z.string()).default([]),
  allowed_skills: z.array(z.string()).default([]),
  limits: z.record(z.string(), z.unknown()).default({}),
  output_contract: z.string().default("member_findings_v1"),
  enabled: z.boolean().default(true),
  delegatable: z.boolean().default(true),
  updated_by: z.string().default("system"),
  updated_at: z.string().default(""),
  change_note: z.string().default(""),
});

export const agentProfileSchema = z.object({
  profile_id: z.string(),
  revision: z.number().int().positive(),
  name: z.string(),
  role: z.string(),
  description: z.string().default(""),
  model_ref: z.string(),
  allowed_tools: z.array(z.string()).default([]),
  allowed_skills: z.array(z.string()).default([]),
  limits: z.object({
    max_tool_calls: z.number().int().default(8),
    max_turns: z.number().int().default(6),
    max_duration_seconds: z.number().int().default(90),
    max_output_chars: z.number().int().default(6000),
  }),
  output_contract: z.string().default("member_findings_v1"),
  enabled: z.boolean(),
  delegatable: z.boolean(),
  builtin: z.boolean().default(false),
  updated_by: z.string().optional(),
  updated_at: z.string().default(""),
  history: z.array(agentProfileHistorySchema).optional(),
});

export const agentProfileListResponseSchema = z.object({
  items: z.array(agentProfileSchema),
  total: z.number().int().nonnegative(),
  can_manage: z.boolean().default(false),
  audit: z.array(z.record(z.string(), z.unknown())).default([]),
});

export const agentProfileSingleResponseSchema = z.object({
  profile: agentProfileSchema,
});

export const agentProfileTrialResponseSchema = z.object({
  profile_id: z.string(),
  revision: z.number().int(),
  name: z.string().optional(),
  role: z.string().optional(),
  model_ref: z.string().optional(),
  status: z.enum(["ready", "blocked"]),
  reason: z.string().optional(),
  sample_goal: z.string().optional(),
  effective_tools: z.array(z.string()).default([]),
  denied_tools: z.array(z.string()).default([]),
  write_access: z.boolean().default(false),
  summary: z.string().optional(),
});

export type AgentProfile = z.infer<typeof agentProfileSchema>;
export type AgentProfileTrialResult = z.infer<typeof agentProfileTrialResponseSchema>;

export function listAgentProfiles() {
  return requestJson("/agent-profiles", agentProfileListResponseSchema);
}

export function createAgentProfile(payload: {
  name: string;
  role: string;
  description?: string;
  model_ref?: string;
  allowed_tools?: string[];
  clone_from?: string;
  enabled?: boolean;
}) {
  return requestJson("/agent-profiles", agentProfileSingleResponseSchema, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function updateAgentProfile(
  profileId: string,
  payload: {
    expected_revision: number;
    name?: string;
    description?: string;
    model_ref?: string;
    allowed_tools?: string[];
    enabled?: boolean;
    change_note?: string;
  },
) {
  return requestJson(`/agent-profiles/${encodeURIComponent(profileId)}`, agentProfileSingleResponseSchema, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export function rollbackAgentProfile(profileId: string, targetRevision: number) {
  return requestJson(`/agent-profiles/${encodeURIComponent(profileId)}/rollback`, agentProfileSingleResponseSchema, {
    method: "POST",
    body: JSON.stringify({ target_revision: targetRevision }),
  });
}

export function trialAgentProfile(profileId: string, sampleGoal: string, requestedTools?: string[]) {
  return requestJson(`/agent-profiles/${encodeURIComponent(profileId)}/trial`, agentProfileTrialResponseSchema, {
    method: "POST",
    body: JSON.stringify({
      sample_goal: sampleGoal,
      requested_tools: requestedTools ?? [],
    }),
  });
}
