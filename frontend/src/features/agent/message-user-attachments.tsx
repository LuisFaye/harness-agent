import { AlertCircle, AlertTriangle, FileSpreadsheet, FileText, FileWarning } from "lucide-react";
import { useState } from "react";

import {
  createAttachmentPreviewItem,
  type PreviewItem,
  PreviewSidebar,
  useOptionalPreviewSidebar,
} from "@/components/preview";
import { apiUrl } from "@/lib/api/client";
import type { Attachment, ConversationMessage } from "@/lib/api/schemas";
import { cn } from "@/lib/utils";

export interface MessageAttachmentView extends Attachment {
  preview_url?: string;
}

interface MessageUserAttachmentsProps {
  attachments: MessageAttachmentView[];
  className?: string;
}

export function MessageUserAttachments({ attachments, className }: MessageUserAttachmentsProps) {
  const previewSidebar = useOptionalPreviewSidebar();
  const [localPreviewItem, setLocalPreviewItem] = useState<PreviewItem | null>(null);

  if (!attachments.length) {
    return null;
  }

  function handleOpenPreview(item: PreviewItem) {
    if (previewSidebar) {
      previewSidebar.openPreview(item);
    } else {
      setLocalPreviewItem(item);
    }
  }

  return (
    <>
      <div
        aria-label="消息附件"
        className={cn("mb-2 flex flex-wrap gap-2", className)}
      >
        {attachments.map((attachment) => {
          const href = apiUrl(attachment.download_url);
          const thumbnailSrc = attachment.preview_url || href;
          const image = isImageAttachment(attachment);
          const previewItem = createAttachmentPreviewItem(attachment);
          const isPreviewActive = Boolean(
            previewItem
            && (previewSidebar
              ? previewSidebar.activeItem?.id === previewItem.id
              : localPreviewItem?.id === previewItem.id),
          );
          const isSheet = [".xlsx", ".xls", ".csv"].includes(attachment.suffix.toLowerCase());
          const badge = resolveCoverageBadge(attachment);
          const commonClass = cn(
            "group flex max-w-full items-center gap-2.5 rounded-2xl border border-border bg-card px-2.5 py-2 text-left text-xs shadow-xs transition-colors hover:border-input hover:bg-muted/35 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            isPreviewActive && "border-primary/45 ring-1 ring-primary/25",
          );
          const label = (
            <>
              {image ? (
                <img
                  alt=""
                  className="size-13 shrink-0 rounded-xl object-cover shadow-2xs"
                  loading="lazy"
                  src={thumbnailSrc}
                />
              ) : (
                <span
                  className={cn(
                    "flex size-12 shrink-0 items-center justify-center rounded-xl border",
                    isSheet
                      ? "border-emerald-500/20 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
                      : "border-primary/20 bg-primary-soft text-primary",
                  )}
                >
                  {isSheet
                    ? <FileSpreadsheet aria-hidden="true" className="size-5" />
                    : <FileText aria-hidden="true" className="size-5" />}
                </span>
              )}
              <span className="min-w-0 space-y-0.5">
                <span className="flex items-center gap-1.5">
                  <strong className="block max-w-44 truncate font-medium text-foreground">
                    {attachment.filename}
                  </strong>
                  {badge ? (
                    <span
                      className={cn(
                        "inline-flex shrink-0 items-center gap-0.5 rounded-full border px-1.5 py-0.5 text-[10px] font-medium leading-none",
                        badge.className,
                      )}
                    >
                      <badge.Icon aria-hidden="true" className="size-2.5" />
                      {badge.label}
                    </span>
                  ) : null}
                </span>
                {attachment.parse_status !== "success" || (attachment.coverage_status && attachment.coverage_status !== "complete") ? (
                  <span
                    className="block max-w-60 truncate text-[11px] text-muted-foreground"
                    title={attachment.parse_message || undefined}
                  >
                    {attachment.parse_message || (previewItem ? "预览" : "下载")}
                  </span>
                ) : null}
              </span>
            </>
          );

          if (previewItem) {
            return (
              <button
                aria-label={`预览附件 ${attachment.filename}`}
                aria-pressed={isPreviewActive}
                className={commonClass}
                key={attachment.id}
                onClick={() => handleOpenPreview(previewItem)}
                title={attachment.parse_message || `在侧边栏预览 ${attachment.filename}`}
                type="button"
              >
                {label}
              </button>
            );
          }

          return (
            <a
              className={commonClass}
              href={href}
              key={attachment.id}
              rel="noreferrer"
              target="_blank"
              title={attachment.parse_message || attachment.filename}
            >
              {label}
            </a>
          );
        })}
      </div>

      {!previewSidebar && localPreviewItem ? (
        <PreviewSidebar
          item={localPreviewItem}
          onClose={() => setLocalPreviewItem(null)}
          variant="overlay"
        />
      ) : null}
    </>
  );
}

function resolveCoverageBadge(attachment: Attachment) {
  const status = attachment.coverage_status || (
    attachment.parse_status === "error"
      ? "error"
      : attachment.parse_status === "no_readable_text"
        ? "no_readable_text"
        : attachment.parse_status === "partial"
          ? "partial"
          : "complete"
  );
  if (status === "partial") {
    return {
      label: "部分读取",
      Icon: AlertTriangle,
      className: "border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-amber-300",
    };
  }
  if (status === "no_readable_text") {
    return {
      label: "无可读正文",
      Icon: FileWarning,
      className: "border-rose-500/30 bg-rose-500/12 text-rose-700 dark:text-rose-300",
    };
  }
  if (status === "error") {
    return {
      label: "解析失败",
      Icon: AlertCircle,
      className: "border-destructive/30 bg-destructive/12 text-destructive",
    };
  }
  return null;
}

export function resolveMessageAttachments(
  message: ConversationMessage,
  sessionAttachments: Attachment[],
): MessageAttachmentView[] {
  const inlineAttachments = message.attachments as MessageAttachmentView[] | undefined;
  if (inlineAttachments?.length) {
    return inlineAttachments;
  }
  const ids = message.attachment_ids ?? [];
  if (!ids.length) {
    return [];
  }
  const lookup = new Map(sessionAttachments.map((item) => [item.id, item]));
  return ids
    .map((id) => lookup.get(id))
    .filter((item): item is Attachment => Boolean(item));
}

function isImageAttachment(attachment: Attachment): boolean {
  if (attachment.content_type.startsWith("image/")) {
    return true;
  }
  return [".png", ".jpg", ".jpeg", ".webp", ".gif"].includes(attachment.suffix.toLowerCase());
}
