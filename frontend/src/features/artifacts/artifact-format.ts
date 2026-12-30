import { resolvePreviewKind, type PreviewKind } from "@/components/preview/preview-types";
import { apiUrl } from "@/lib/api/client";

export type ArtifactPreviewKind = PreviewKind;

export function artifactPreviewKind(suffix: string, contentType?: string): ArtifactPreviewKind {
  return resolvePreviewKind(suffix, contentType);
}

export function artifactDownloadHref(downloadUrl: string): string {
  return apiUrl(downloadUrl);
}

export function formatArtifactSize(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatArtifactDate(value: string | null): string {
  if (!value) {
    return "";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

export function suffixLabel(suffix: string): string {
  const normalized = suffix.replace(/^\./, "").toUpperCase();
  return normalized || "FILE";
}
