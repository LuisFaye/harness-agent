import { AlertCircle, AlertTriangle, CheckCircle2, FileDown, FileSpreadsheet, FileText, FileWarning } from "lucide-react";
import { useState } from "react";

import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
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
  const [previewAttachment, setPreviewAttachment] = useState<MessageAttachmentView | null>(null);

  if (!attachments.length) {
    return null;
  }

  const previewHref = previewAttachment
    ? apiUrl(previewAttachment.download_url)
    : "";
  const previewSrc = previewAttachment?.preview_url || previewHref;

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
          const isSheet = [".xlsx", ".xls", ".csv"].includes(attachment.suffix.toLowerCase());
          const badge = resolveCoverageBadge(attachment);
          const commonClass =
            "group flex max-w-full items-center gap-2.5 rounded-2xl border border-white/80 bg-white/80 px-2.5 py-2 text-left text-xs shadow-xs backdrop-blur-md transition-all hover:border-primary/40 hover:bg-white/95 hover:shadow-md hover:shadow-sky-500/8 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:border-slate-700/55 dark:bg-slate-900/70 dark:hover:bg-slate-900/90";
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
                  <span
                    className={cn(
                      "inline-flex shrink-0 items-center gap-0.5 rounded-full border px-1.5 py-0.5 text-[10px] font-medium leading-none",
                      badge.className,
                    )}
                  >
                    <badge.Icon aria-hidden="true" className="size-2.5" />
                    {badge.label}
                  </span>
                </span>
                <span
                  className="block max-w-60 truncate text-[11px] text-muted-foreground"
                  title={attachment.parse_message || undefined}
                >
                  {attachment.parse_message || (image ? "点击预览" : "点击下载")}
                </span>
              </span>
            </>
          );

          if (image) {
            return (
              <button
                className={commonClass}
                key={attachment.id}
                onClick={() => setPreviewAttachment(attachment)}
                title={attachment.parse_message || attachment.filename}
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

      <Dialog
        onOpenChange={(open) => {
          if (!open) {
            setPreviewAttachment(null);
          }
        }}
        open={previewAttachment !== null}
      >
        <DialogContent className="flex max-h-[calc(100svh-2rem)] flex-col overflow-hidden sm:max-w-4xl">
          <DialogHeader className="pr-8">
            <DialogTitle className="truncate" title={previewAttachment?.filename}>
              {previewAttachment?.filename}
            </DialogTitle>
          </DialogHeader>
          <div className="min-h-0 min-w-0 flex-1 overflow-auto">
            {previewAttachment ? (
              <img
                alt={previewAttachment.filename}
                className="mx-auto max-h-[min(70vh,720px)] max-w-full rounded-xl object-contain"
                src={previewSrc}
              />
            ) : null}
          </div>
          <DialogFooter>
            <a
              className="inline-flex h-11 items-center justify-center gap-2 rounded-xl border border-border bg-background px-3 text-sm font-medium hover:bg-muted"
              href={previewHref}
              rel="noopener noreferrer"
              target="_blank"
            >
              <FileDown aria-hidden="true" className="size-4" />
              下载原图
            </a>
          </DialogFooter>
        </DialogContent>
      </Dialog>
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
  return {
    label: "完整",
    Icon: CheckCircle2,
    className: "border-emerald-500/25 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300",
  };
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
