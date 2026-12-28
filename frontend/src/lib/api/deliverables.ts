import { z } from "zod";

import { apiUrl, requestJson } from "./client";

export const deliverableVersionItemSchema = z.object({
  deliverable_id: z.string().optional(),
  version: z.number().int().positive(),
  filename: z.string(),
  suffix: z.string().optional(),
  run_id: z.string(),
  sha256: z.string().optional(),
  size_bytes: z.number().int().nonnegative(),
  note: z.string().optional(),
  verification_status: z.string().optional(),
  rolled_back_from_version: z.number().int().nullable().optional(),
  openable: z.string(),
  content_check: z.string(),
  layout_check: z.string(),
  diagnostics: z.array(z.string()).default([]),
  created_at: z.string(),
});

export const deliverableVersionListSchema = z.object({
  deliverable_id: z.string(),
  items: z.array(deliverableVersionItemSchema),
  total: z.number().int().nonnegative(),
});

export const deliverableDiffSchema = z.object({
  kind: z.enum(["text", "xlsx", "binary"]),
  from_version: z.number().int().positive(),
  to_version: z.number().int().positive(),
  layout_check: z.string(),
  changed: z.boolean().optional(),
  unified_diff: z.array(z.string()).optional(),
  sheet_diffs: z
    .array(
      z.object({
        sheet_name: z.string(),
        row_delta: z.number().int(),
        col_delta: z.number().int(),
        total_cell_changes: z.number().int(),
      }),
    )
    .optional(),
  note: z.string().optional(),
});

export const deliverableRollbackResponseSchema = z.object({
  version: deliverableVersionItemSchema,
});

export function listDeliverableVersions(deliverableId: string) {
  return requestJson(
    `/deliverables/${encodeURIComponent(deliverableId)}/versions`,
    deliverableVersionListSchema,
  );
}

export function diffDeliverableVersions(deliverableId: string, fromVersion: number, toVersion: number) {
  return requestJson(
    `/deliverables/${encodeURIComponent(deliverableId)}/diff?from_version=${fromVersion}&to_version=${toVersion}`,
    deliverableDiffSchema,
  );
}

export function rollbackDeliverableVersion(deliverableId: string, targetVersion: number) {
  return requestJson(
    `/deliverables/${encodeURIComponent(deliverableId)}/rollback`,
    deliverableRollbackResponseSchema,
    {
      method: "POST",
      body: JSON.stringify({ target_version: targetVersion }),
    },
  );
}

export function deliverableVersionDownloadUrl(deliverableId: string, version: number): string {
  return apiUrl(`/deliverables/${encodeURIComponent(deliverableId)}/versions/${version}/download`);
}
