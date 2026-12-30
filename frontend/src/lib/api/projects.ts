import { requestJson } from "./client";
import { z } from "zod";

export const projectDocSchema = z.object({
  doc_id: z.string(),
  project_id: z.string(),
  title: z.string(),
  source: z.string(),
  version: z.number(),
  parse_status: z.string(),
  authorized: z.boolean(),
  deleted: z.boolean(),
  updated_at: z.string(),
});

export const experienceMemorySchema = z.object({
  candidate_id: z.string(),
  project_id: z.string(),
  task_id: z.string(),
  content: z.string(),
  applicability: z.string(),
  expiry_condition: z.string(),
  status: z.string(),
});

export const projectSpaceSchema = z.object({
  project_id: z.string(),
  owner_user_id: z.string(),
  name: z.string(),
  description: z.string().default(""),
  rules: z.array(z.string()).default([]),
  allowed_tools: z.array(z.string()).default([]),
  session_ids: z.array(z.string()).default([]),
  documents: z.array(projectDocSchema).default([]),
  experience_memories: z.array(experienceMemorySchema).default([]),
  updated_at: z.string(),
});

export const projectListSchema = z.object({
  items: z.array(projectSpaceSchema),
  total: z.number(),
});

export const knowledgeHitSchema = z.object({
  doc_id: z.string(),
  title: z.string(),
  source: z.string(),
  version: z.number(),
  location: z.string(),
  snippet: z.string(),
  score: z.number(),
});

export const knowledgeSearchResponseSchema = z.object({
  project_id: z.string(),
  query: z.string(),
  items: z.array(knowledgeHitSchema),
  total: z.number(),
});

export type ProjectSpace = z.infer<typeof projectSpaceSchema>;
export type KnowledgeHit = z.infer<typeof knowledgeHitSchema>;

export function listProjects() {
  return requestJson("/projects", projectListSchema);
}

export function createProject(payload: { name: string; description?: string; rules: string[] }) {
  return requestJson("/projects", projectSpaceSchema, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function searchProjectKnowledge(projectId: string, query: string) {
  return requestJson(
    `/projects/${encodeURIComponent(projectId)}/search?q=${encodeURIComponent(query)}&top_k=5`,
    knowledgeSearchResponseSchema,
  );
}

export function revokeProjectDocument(projectId: string, docId: string) {
  return requestJson(
    `/projects/${encodeURIComponent(projectId)}/documents/${encodeURIComponent(docId)}/revoke`,
    projectDocSchema,
    { method: "POST" },
  );
}

export function confirmExperienceMemory(projectId: string, candidateId: string, approved: boolean) {
  return requestJson(
    `/projects/${encodeURIComponent(projectId)}/experience/${encodeURIComponent(candidateId)}`,
    experienceMemorySchema,
    { method: "POST", body: JSON.stringify({ approved }) },
  );
}
