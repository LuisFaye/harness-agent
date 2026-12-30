import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowDownToLine,
  CheckCircle2,
  Eye,
  FileCode2,
  FileImage,
  FileSpreadsheet,
  FileText,
  History,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";

import {
  createArtifactPreviewItem,
  PreviewSidebar,
  useOptionalPreviewSidebar,
} from "@/components/preview";
import { Button } from "@/components/ui/button";
import {
  deliverableVersionDownloadUrl,
  diffDeliverableVersions,
  listDeliverableVersions,
  rollbackDeliverableVersion,
} from "@/lib/api/deliverables";
import type { Artifact } from "@/lib/api/schemas";
import { cn } from "@/lib/utils";
import { artifactDownloadHref, formatArtifactDate, formatArtifactSize, suffixLabel } from "./artifact-format";
import {
  type DeliverableDiffSummary,
  type DeliverableVersionItem,
  DeliverableVersionDrawer,
} from "./deliverable-version-drawer";

export function ArtifactCard({
  artifact,
  deliverableId,
}: {
  artifact: Artifact;
  deliverableId?: string | undefined;
}) {
  const previewSidebar = useOptionalPreviewSidebar();
  const [localPreviewOpen, setLocalPreviewOpen] = useState(false);
  const [versionsOpen, setVersionsOpen] = useState(false);
  const resolvedDeliverableId = deliverableId ?? artifact.deliverable_id ?? `deliv-${artifact.session_id}-${artifact.artifact_id}`;
  const previewItem = createArtifactPreviewItem(artifact);
  const canPreview = previewItem !== null;
  const isPreviewActive = Boolean(
    previewItem
    && (previewSidebar ? previewSidebar.activeItem?.id === previewItem.id : localPreviewOpen),
  );
  const suffix = artifact.suffix.toLowerCase().replace(/^\./, "");

  function handleOpenPreview() {
    if (!previewItem) {
      return;
    }
    if (previewSidebar) {
      previewSidebar.openPreview(previewItem);
    } else {
      setLocalPreviewOpen(true);
    }
  }

  const isImage = ["png", "jpg", "jpeg", "webp", "gif", "svg"].includes(suffix);
  const isSheet = ["csv", "xlsx", "xls"].includes(suffix);
  const isCode = ["json", "html", "js", "ts", "py", "sql", "sh", "css"].includes(suffix);

  const Icon = isImage ? FileImage
    : isSheet ? FileSpreadsheet
    : isCode ? FileCode2 : FileText;

  const iconTint = isImage ? "border-rose-500/25 bg-rose-500/12 text-rose-500"
    : isSheet ? "border-emerald-500/25 bg-emerald-500/12 text-emerald-600 dark:text-emerald-400"
    : isCode ? "border-indigo-500/25 bg-indigo-500/12 text-indigo-500"
    : "border-primary/25 bg-primary-soft text-primary";

  const validation = artifact.validation;
  const hasFailedValidation = validation?.overall_status === "failed";
  const hasWarningValidation = validation?.overall_status === "warning";

  return (
    <li
      className={cn(
        "artifact-tile group/artifact min-w-0 rounded-2xl px-3.5 py-2.5 transition-all",
        hasFailedValidation
          ? "border-rose-500/35 bg-rose-50/70 dark:border-rose-500/30 dark:bg-rose-950/25"
          : hasWarningValidation
            ? "border-amber-500/35 bg-amber-50/65 dark:border-amber-500/30 dark:bg-amber-950/20"
            : "",
        isPreviewActive && "border-primary/45 ring-1 ring-primary/25",
      )}
    >
      <div className="flex min-w-0 items-center gap-2.5">
        <span className={cn("grid size-8 shrink-0 place-items-center rounded-xl border text-xs shadow-2xs", iconTint)}>
          <Icon aria-hidden="true" className="size-4" />
        </span>
        <div className="min-w-0 flex-1">
          {canPreview ? (
            <button
              aria-label={`预览 ${artifact.filename}`}
              className="block w-full truncate text-left text-xs font-semibold text-foreground transition-colors hover:text-primary focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              onClick={handleOpenPreview}
              title={artifact.filename}
              type="button"
            >
              {artifact.filename}
            </button>
          ) : (
            <strong className="block truncate text-xs font-semibold text-foreground" title={artifact.filename}>
              {artifact.filename}
            </strong>
          )}
          <p className="flex flex-wrap items-center gap-x-1.5 text-[10.5px] font-mono text-muted-foreground">
            <span>{suffixLabel(artifact.suffix)}</span>
            <span aria-hidden="true" className="opacity-40">·</span>
            <span>{formatArtifactSize(artifact.size)}</span>
            {artifact.retained ? (
              <>
                <span aria-hidden="true" className="opacity-40">·</span>
                <span className="font-sans font-medium text-primary">已保留</span>
              </>
            ) : null}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-0.5">
          {canPreview ? (
            <Button
              aria-label={`预览 ${artifact.filename}`}
              aria-pressed={isPreviewActive}
              className={cn(
                "size-7.5 rounded-xl transition-colors hover:bg-primary-soft hover:text-primary",
                isPreviewActive ? "bg-primary-soft text-primary" : "text-muted-foreground",
              )}
              onClick={handleOpenPreview}
              size="icon-xs"
              title={`在侧边栏预览 ${artifact.filename}`}
              type="button"
              variant="ghost"
            >
              <Eye aria-hidden="true" className="size-3.5" />
            </Button>
          ) : null}
          <Button
            aria-expanded={versionsOpen}
            aria-label={`版本历史 ${artifact.filename}`}
            className="size-7.5 rounded-xl text-muted-foreground transition-colors hover:bg-primary-soft hover:text-primary"
            onClick={() => setVersionsOpen((v) => !v)}
            size="icon-xs"
            title={`版本历史 ${artifact.filename}`}
            type="button"
            variant={versionsOpen ? "secondary" : "ghost"}
          >
            <History aria-hidden="true" className="size-3.5" />
          </Button>
          <a
            aria-label={`下载 ${artifact.filename}`}
            className="grid size-7.5 place-items-center rounded-xl text-muted-foreground transition-colors hover:bg-primary-soft hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            href={artifactDownloadHref(artifact.download_url)}
            rel="noopener noreferrer"
            target="_blank"
            title={`下载 ${artifact.filename}`}
          >
            <ArrowDownToLine aria-hidden="true" className="size-3.5" />
          </a>
        </div>
      </div>

      {/* 阶段 1.3 三态校验胶囊：可打开 / 内容校验 / 排版检查 */}
      {validation ? (
        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[10px]">
          <span
            className={cn(
              "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-medium",
              validation.openable === "passed"
                ? "border-emerald-500/25 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                : "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300",
            )}
          >
            {validation.openable === "passed"
              ? <CheckCircle2 aria-hidden="true" className="size-2.5" />
              : <ShieldAlert aria-hidden="true" className="size-2.5" />}
            {validation.openable === "passed" ? "可正常打开" : "打开失败"}
          </span>
          <span
            className={cn(
              "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-medium",
              validation.content_check === "passed"
                ? "border-sky-500/25 bg-sky-500/10 text-sky-700 dark:text-sky-300"
                : validation.content_check === "failed"
                  ? "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300"
                  : "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300",
            )}
          >
            {validation.content_check === "passed"
              ? <ShieldCheck aria-hidden="true" className="size-2.5" />
              : <AlertTriangle aria-hidden="true" className="size-2.5" />}
            {validation.content_check === "passed"
              ? "内容已核验"
              : validation.content_check === "failed"
                ? "内容异常"
                : "内容待核验"}
          </span>
          <span className="inline-flex items-center rounded-full border border-border/70 bg-muted/50 px-2 py-0.5 text-muted-foreground">
            {validation.layout_check === "passed"
              ? "排版已检查"
              : validation.layout_check === "failed"
                ? "排版异常"
                : "未检查排版"}
          </span>
        </div>
      ) : null}

      {validation?.diagnostics && validation.diagnostics.length > 0 ? (
        <div
          className={cn(
            "mt-2 rounded-xl border px-2.5 py-1.5 text-[11px] leading-relaxed",
            hasFailedValidation
              ? "border-rose-500/25 bg-rose-500/8 text-rose-700 dark:text-rose-300"
              : "border-amber-500/25 bg-amber-500/8 text-amber-800 dark:text-amber-300",
          )}
          role="status"
        >
          {validation.diagnostics.join("；")}
        </div>
      ) : null}

      {artifact.summary ? (
        <p className="mt-2 line-clamp-2 rounded-xl bg-muted/35 px-2.5 py-1.5 text-[11px] leading-relaxed text-muted-foreground">
          {artifact.summary}
        </p>
      ) : null}
      <div className="mt-2 flex min-w-0 items-center justify-between gap-2 border-t border-border/50 pt-1.5 text-[10.5px] text-muted-foreground/80">
        <span className="min-w-0 truncate" title={artifact.source_path || undefined}>
          {artifact.source_kind === "workspace_snapshot" && artifact.source_path
            ? artifact.source_path
            : formatArtifactDate(artifact.created_at)}
        </span>
        {canPreview ? (
          <button
            className={cn(
              "inline-flex shrink-0 items-center gap-1 font-medium transition-colors hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              isPreviewActive ? "text-primary" : "text-muted-foreground",
            )}
            onClick={handleOpenPreview}
            type="button"
          >
            {isPreviewActive ? "预览中" : "预览"}
          </button>
        ) : null}
      </div>
      {!previewSidebar && localPreviewOpen && previewItem ? (
        <PreviewSidebar
          item={previewItem}
          onClose={() => setLocalPreviewOpen(false)}
          variant="overlay"
        />
      ) : null}
      {versionsOpen ? (
        <ArtifactVersionsSection
          deliverableId={resolvedDeliverableId}
          filename={artifact.filename}
        />
      ) : null}
    </li>
  );
}

function ArtifactVersionsSection({
  deliverableId,
  filename,
}: {
  deliverableId: string;
  filename: string;
}) {
  const [versions, setVersions] = useState<DeliverableVersionItem[]>([]);
  const [diff, setDiff] = useState<DeliverableDiffSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [rollingBack, setRollingBack] = useState(false);

  const loadVersions = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const res = await listDeliverableVersions(deliverableId);
      setVersions(res.items);
      if (res.items.length >= 2) {
        const prev = res.items[res.items.length - 2]!.version;
        const latest = res.items[res.items.length - 1]!.version;
        try {
          setDiff(await diffDeliverableVersions(deliverableId, prev, latest));
        } catch (err) {
          setDiff(null);
          setActionError(err instanceof Error ? err.message : "版本对比失败");
        }
      } else {
        setDiff(null);
      }
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "请稍后重试");
    } finally {
      setLoading(false);
    }
  }, [deliverableId]);

  useEffect(() => {
    void loadVersions();
  }, [loadVersions]);

  async function handleRollback(targetVersion: number) {
    if (rollingBack) return;
    setRollingBack(true);
    setActionError(null);
    try {
      await rollbackDeliverableVersion(deliverableId, targetVersion);
      await loadVersions();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "版本回退失败");
    } finally {
      setRollingBack(false);
    }
  }

  return (
    <div className="mt-2.5">
      {loading ? (
        <p className="rounded-xl border border-border/60 bg-background/70 px-3 py-2 text-xs text-muted-foreground" role="status">
          正在加载版本历史...
        </p>
      ) : loadError ? (
        <p className="rounded-xl border border-rose-500/30 bg-rose-500/8 px-3 py-2 text-xs text-rose-700 dark:text-rose-200" role="alert">
          版本历史加载失败：{loadError}
        </p>
      ) : versions.length === 0 ? (
        <p className="rounded-xl border border-border/60 bg-background/70 px-3 py-2 text-xs text-muted-foreground">
          暂无历史版本记录。
        </p>
      ) : (
        <div className="space-y-2">
          {actionError ? (
            <p className="rounded-xl border border-rose-500/30 bg-rose-500/8 px-3 py-2 text-xs text-rose-700 dark:text-rose-200" role="alert">
              {actionError}
            </p>
          ) : null}
          <DeliverableVersionDrawer
            diff={diff}
            onDownload={(ver) => {
              const url = deliverableVersionDownloadUrl(deliverableId, ver);
              const link = document.createElement("a");
              link.download = versions.find((item) => item.version === ver)?.filename ?? filename;
              link.href = url;
              link.click();
            }}
            onRollback={(ver) => void handleRollback(ver)}
            title={filename}
            versions={versions}
          />
        </div>
      )}
    </div>
  );
}
