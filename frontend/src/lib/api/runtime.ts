import { z } from "zod";

import { requestJson } from "./client";

export const runtimeCapabilitiesSchema = z.object({
  protocol_version: z.string().default("2.0"),
  status: z.enum(["collaboration_ready", "single_agent_only", "legacy_backend"]).default("single_agent_only"),
  status_message: z.string().default("当前服务仅支持单智能体"),
  frontend_build: z.record(z.string(), z.unknown()).optional(),
  backend_build: z
    .object({
      version: z.string().nullish(),
      commit: z.string().nullish(),
      build_id: z.string().nullish(),
      started_at: z.string().nullish(),
      agno_version: z.string().nullish(),
    })
    .optional(),
  parallel_mode_default: z.string().default("single_agent"),
  max_parallel_readonly_members: z.number().int().positive().default(1),
  execution_modes: z.array(z.string()).default(["single", "workflow"]),
  allowed_execution_preferences: z.array(z.enum(["auto", "single", "team"])).default(["auto", "single"]),
  features: z
    .object({
      team_collaboration: z.boolean().default(false),
      task_planning: z.boolean().default(false),
      auto_routing: z.boolean().default(false),
      parallel_readonly: z.boolean().default(false),
      agent_profiles: z.boolean().default(false),
      agent_profiles_manage: z.boolean().default(false),
      background_execution: z.boolean().default(false),
      durable_queue: z.boolean().default(false),
      scheduler: z.boolean().default(false),
    })
    .default({
      team_collaboration: false,
      task_planning: false,
      auto_routing: false,
      parallel_readonly: false,
      agent_profiles: false,
      agent_profiles_manage: false,
      background_execution: false,
      durable_queue: false,
      scheduler: false,
    }),
  disabled_reasons: z.record(z.string(), z.string()).default({}),
});

export type RuntimeCapabilities = z.infer<typeof runtimeCapabilitiesSchema>;

export const LEGACY_FALLBACK_CAPABILITIES: RuntimeCapabilities = {
  protocol_version: "2.0",
  status: "legacy_backend",
  status_message: "服务版本需更新 · 已回退基础单智能体聊天",
  parallel_mode_default: "single_agent",
  max_parallel_readonly_members: 1,
  execution_modes: ["single", "workflow"],
  allowed_execution_preferences: ["auto", "single"],
  features: {
    team_collaboration: false,
    task_planning: false,
    auto_routing: false,
    parallel_readonly: false,
    agent_profiles: false,
    agent_profiles_manage: false,
    background_execution: false,
    durable_queue: false,
    scheduler: false,
  },
  disabled_reasons: {
    team_collaboration: "当前连接的后端未提供 /runtime/capabilities 接口，已回退基础聊天并停用不支持的协作操作。",
  },
};

export async function getRuntimeCapabilities(): Promise<RuntimeCapabilities> {
  try {
    return await requestJson("/runtime/capabilities", runtimeCapabilitiesSchema);
  } catch {
    return LEGACY_FALLBACK_CAPABILITIES;
  }
}
