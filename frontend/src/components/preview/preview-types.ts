import { apiUrl } from "@/lib/api/client";
import type { Artifact, Attachment } from "@/lib/api/schemas";

export type PreviewKind = "markdown" | "text" | "image" | "pdf" | "docx" | "html" | "none";

export interface PreviewItem {
  id: string;
  title: string;
  kind: PreviewKind;
  /** Resource URL rendered inside the preview pane (may be data:/blob:/API URL). */
  src: string;
  /** Download URL used for downloading or opening the original file. */
  downloadUrl: string;
  /** Optional source tag displayed in the header (e.g. "产物" / "附件"). */
  badge?: string;
  /** Optional compact metadata line (e.g. "MD · 6.3 KB"). */
  meta?: string;
  /** Optional contextual note shown beneath the title. */
  description?: string;
  /** Optional download CTA label (defaults to "下载"). */
  downloadLabel?: string;
}

const IMAGE_SUFFIXES = new Set([".png", ".jpg", ".jpeg", ".webp", ".gif"]);
const HTML_SUFFIXES = new Set([".html", ".htm", ".svg"]);
const TEXT_SUFFIXES = new Set([
  ".txt",
  ".csv",
  ".json",
  ".log",
  ".xml",
  ".yaml",
  ".yml",
  ".sql",
  ".py",
  ".ts",
  ".tsx",
  ".js",
  ".jsx",
  ".css",
  ".sh",
]);

export function resolvePreviewKind(suffix: string, contentType?: string): PreviewKind {
  const normalized = suffix.trim().toLowerCase();
  const dotted = normalized && !normalized.startsWith(".") ? `.${normalized}` : normalized;

  if (dotted === ".md" || dotted === ".markdown") {
    return "markdown";
  }
  if (HTML_SUFFIXES.has(dotted)) {
    return "html";
  }
  if (TEXT_SUFFIXES.has(dotted)) {
    return "text";
  }
  if (IMAGE_SUFFIXES.has(dotted)) {
    return "image";
  }
  if (dotted === ".pdf") {
    return "pdf";
  }
  if (dotted === ".docx") {
    return "docx";
  }

  const normalizedType = (contentType ?? "").toLowerCase();
  if (normalizedType.startsWith("image/")) {
    return normalizedType.includes("svg") ? "html" : "image";
  }
  if (normalizedType === "application/pdf") {
    return "pdf";
  }
  if (normalizedType === "text/markdown") {
    return "markdown";
  }
  if (normalizedType === "text/html") {
    return "html";
  }
  if (normalizedType.startsWith("text/") || normalizedType === "application/json") {
    return "text";
  }

  return "none";
}

export function previewDescriptionForKind(kind: PreviewKind): string {
  if (kind === "docx") {
    return "版式预览，完整文件请下载后用 Word 打开";
  }
  if (kind === "html") {
    return "脚本交互请下载后打开";
  }
  return "";
}

function formatByteSize(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function suffixBadge(suffix: string): string {
  return suffix.replace(/^\./, "").toUpperCase() || "FILE";
}

export function createArtifactPreviewItem(artifact: Artifact): PreviewItem | null {
  const kind = resolvePreviewKind(artifact.suffix, artifact.content_type);
  if (kind === "none") {
    return null;
  }
  const href = apiUrl(artifact.download_url);
  return {
    id: `artifact:${artifact.artifact_id}`,
    title: artifact.filename,
    kind,
    src: href,
    downloadUrl: href,
    badge: "产物",
    meta: `${suffixBadge(artifact.suffix)} · ${formatByteSize(artifact.size)}`,
    description: previewDescriptionForKind(kind),
    downloadLabel: "下载",
  };
}

export interface PreviewableAttachment extends Pick<
  Attachment,
  "id" | "filename" | "suffix" | "content_type" | "download_url"
> {
  size?: number;
  preview_url?: string;
}

export function createAttachmentPreviewItem(
  attachment: PreviewableAttachment,
): PreviewItem | null {
  const kind = resolvePreviewKind(attachment.suffix, attachment.content_type);
  if (kind === "none") {
    return null;
  }
  const downloadUrl = apiUrl(attachment.download_url);
  const src = attachment.preview_url || downloadUrl;
  const metaParts = [suffixBadge(attachment.suffix)];
  if (typeof attachment.size === "number" && Number.isFinite(attachment.size)) {
    metaParts.push(formatByteSize(attachment.size));
  }
  return {
    id: `attachment:${attachment.id}`,
    title: attachment.filename,
    kind,
    src,
    downloadUrl,
    badge: "附件",
    meta: metaParts.join(" · "),
    description: previewDescriptionForKind(kind),
    downloadLabel: kind === "image" ? "下载原图" : "下载",
  };
}

export function createLocalFilePreviewItem(params: {
  id: string;
  file: File;
  previewUrl?: string | undefined;
  uploadedAttachment?: Attachment | null | undefined;
}): PreviewItem | null {
  if (params.uploadedAttachment) {
    return createAttachmentPreviewItem({
      ...params.uploadedAttachment,
      ...(params.previewUrl ? { preview_url: params.previewUrl } : {}),
    });
  }
  const filename = params.file.name || "未命名附件";
  const dotIdx = filename.lastIndexOf(".");
  const suffix = dotIdx >= 0 ? filename.slice(dotIdx) : "";
  const kind = resolvePreviewKind(suffix, params.file.type);
  if (kind === "none" || !params.previewUrl) {
    return null;
  }
  return {
    id: `pending:${params.id}`,
    title: filename,
    kind,
    src: params.previewUrl,
    downloadUrl: params.previewUrl,
    badge: "待发附件",
    meta: `${suffixBadge(suffix)} · ${formatByteSize(params.file.size)}`,
    description: previewDescriptionForKind(kind),
    downloadLabel: kind === "image" ? "下载原图" : "下载",
  };
}
