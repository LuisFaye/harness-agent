import {
  ExternalLink,
  FileCode2,
  FileDown,
  FileImage,
  FileText,
  Maximize2,
  Minimize2,
  X,
} from "lucide-react";
import { type PointerEvent as ReactPointerEvent, useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

import { PreviewBody } from "./preview-body";
import type { PreviewItem, PreviewKind } from "./preview-types";

const PREVIEW_SIDEBAR_WIDTH_KEY = "harness-agent-preview-sidebar-width";
const DEFAULT_SIDEBAR_WIDTH = 520;
const MIN_SIDEBAR_WIDTH = 340;
const MAX_SIDEBAR_WIDTH = 820;

export interface PreviewSidebarProps {
  item: PreviewItem | null;
  onClose: () => void;
  /**
   * - "embedded": renders inside a parent right-sidebar container (such as AgentPage's BoardUI right island)
   * - "docked": renders as a desktop split-pane right sidebar (with drag resizer) and mobile right slide-over drawer
   * - "overlay": renders as a standalone right slide-over drawer fallback
   */
  variant?: "embedded" | "docked" | "overlay";
  className?: string;
}

export function PreviewSidebar({
  item,
  onClose,
  variant = "docked",
  className,
}: PreviewSidebarProps) {
  const [width, setWidth] = useState<number>(() => {
    try {
      const stored = Number(window.localStorage.getItem(PREVIEW_SIDEBAR_WIDTH_KEY));
      if (Number.isFinite(stored) && stored >= MIN_SIDEBAR_WIDTH && stored <= MAX_SIDEBAR_WIDTH) {
        return stored;
      }
    } catch {
      // 忽略本地存储异常
    }
    return DEFAULT_SIDEBAR_WIDTH;
  });
  const [expanded, setExpanded] = useState(false);
  const [resizing, setResizing] = useState(false);

  // 按 Escape 收起预览侧边栏（避免打断输入框内操作）
  useEffect(() => {
    if (!item) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) {
        return;
      }
      const target = event.target as HTMLElement | null;
      if (
        target
        && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)
      ) {
        return;
      }
      onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [item, onClose]);

  if (!item) {
    return null;
  }

  const effectiveWidth = expanded ? MAX_SIDEBAR_WIDTH : width;

  function startResize(event: ReactPointerEvent<HTMLDivElement>) {
    event.preventDefault();
    const startX = event.clientX;
    const startWidth = effectiveWidth;
    setResizing(true);

    const onPointerMove = (moveEvent: PointerEvent) => {
      const delta = startX - moveEvent.clientX;
      const next = Math.max(MIN_SIDEBAR_WIDTH, Math.min(MAX_SIDEBAR_WIDTH, startWidth + delta));
      setExpanded(false);
      setWidth(next);
    };

    const onPointerUp = (upEvent: PointerEvent) => {
      const delta = startX - upEvent.clientX;
      const finalWidth = Math.max(MIN_SIDEBAR_WIDTH, Math.min(MAX_SIDEBAR_WIDTH, startWidth + delta));
      setResizing(false);
      try {
        window.localStorage.setItem(PREVIEW_SIDEBAR_WIDTH_KEY, String(Math.round(finalWidth)));
      } catch {
        // 忽略本地存储异常
      }
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
    };

    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", onPointerUp);
  }

  const panelContent = (
    <aside
      aria-label={`文件预览：${item.title}`}
      className={cn(
        "flex h-full min-h-0 w-full flex-col overflow-hidden",
        variant === "embedded" ? "bg-transparent" : "bg-(--chat-island)",
        className,
      )}
      data-slot="preview-sidebar"
    >
      <PreviewSidebarHeader
        expanded={expanded}
        item={item}
        onClose={onClose}
        onToggleExpand={() => setExpanded((value) => !value)}
        showWindowControls={variant !== "embedded"}
      />
      <div className="min-h-0 min-w-0 flex-1 overflow-hidden">
        <PreviewBody item={item} key={`${item.id}:${item.src}`} />
      </div>
    </aside>
  );

  if (variant === "embedded") {
    return panelContent;
  }

  if (variant === "overlay") {
    return (
      <>
        <div
          aria-hidden="true"
          className="fixed inset-0 z-40 bg-black/20 backdrop-blur-xs animate-in fade-in duration-150"
          onClick={onClose}
        />
        <div
          className="fixed inset-y-2 right-2 z-50 flex h-[calc(100dvh-16px)] w-[min(94vw,540px)] flex-col overflow-hidden rounded-3xl border border-border bg-(--chat-island) shadow-2xl animate-in fade-in slide-in-from-right-4 duration-200"
        >
          {panelContent}
        </div>
      </>
    );
  }

  // variant === "docked": 桌面端右侧分栏（可拖拽调宽），移动端右侧滑出抽屉
  return (
    <>
      <div
        aria-label="调整预览侧边栏宽度"
        aria-orientation="vertical"
        className="group/resizer hidden w-4 shrink-0 cursor-col-resize items-center justify-center lg:flex"
        onPointerDown={startResize}
        role="separator"
        title="拖拽调整预览宽度"
      >
        <span
          className={cn(
            "h-10 w-1 rounded-full bg-border transition-all duration-150 group-hover/resizer:h-16 group-hover/resizer:bg-primary/65",
            resizing && "h-20 bg-primary",
          )}
        />
      </div>
      <div
        aria-hidden="true"
        className="fixed inset-0 z-30 bg-black/25 backdrop-blur-xs lg:hidden"
        onClick={onClose}
      />
      <div
        className={cn(
          "fixed inset-y-2 right-2 z-40 flex h-[calc(100dvh-16px)] w-[min(94vw,520px)] shrink-0 flex-col overflow-hidden rounded-3xl border border-border bg-(--chat-island) shadow-2xl animate-in fade-in slide-in-from-right-4 duration-200",
          "lg:static lg:h-full lg:w-[min(var(--preview-sidebar-w),56vw)] lg:border lg:border-border/70 lg:shadow-none",
          resizing && "select-none",
        )}
        style={{ ["--preview-sidebar-w" as string]: `${effectiveWidth}px` }}
      >
        {panelContent}
      </div>
    </>
  );
}

function PreviewSidebarHeader({
  item,
  expanded,
  onToggleExpand,
  onClose,
  showWindowControls,
}: {
  item: PreviewItem;
  expanded: boolean;
  onToggleExpand: () => void;
  onClose: () => void;
  showWindowControls: boolean;
}) {
  const { Icon, tint } = iconMetaForKind(item.kind);
  const canOpenExternally = Boolean(
    item.downloadUrl && !item.downloadUrl.startsWith("data:") && !item.downloadUrl.startsWith("blob:"),
  );

  return (
    <header className="flex shrink-0 items-center justify-between gap-2 border-b border-border/65 px-3 py-2">
      <div className="flex min-w-0 flex-1 items-center gap-2">
        <span className={cn("grid size-7 shrink-0 place-items-center rounded-lg border shadow-2xs", tint)}>
          <Icon aria-hidden="true" className="size-3.5" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-1.5">
            <h2 className="truncate text-[13px] font-semibold tracking-tight text-foreground" title={item.title}>
              {item.title}
            </h2>
            {item.badge ? (
              <span className="shrink-0 rounded-full bg-primary-soft px-1.5 py-0.5 text-[10px] font-medium text-primary">
                {item.badge}
              </span>
            ) : null}
          </div>
          {item.meta || item.description ? (
            <p className="truncate text-[11px] text-muted-foreground" title={item.description || item.meta}>
              {item.meta ? <span className="font-mono">{item.meta}</span> : null}
              {item.meta && item.description ? (
                <span aria-hidden="true" className="mx-1.5 opacity-45">·</span>
              ) : null}
              {item.description ? <span>{item.description}</span> : null}
            </p>
          ) : null}
        </div>
      </div>

      <div className="flex shrink-0 items-center gap-1">
        {canOpenExternally ? (
          <a
            aria-label={`在新标签页打开 ${item.title}`}
            className="grid size-7.5 place-items-center rounded-lg text-muted-foreground transition-colors hover:bg-muted/80 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            href={item.downloadUrl}
            rel="noopener noreferrer"
            target="_blank"
            title="新标签页打开"
          >
            <ExternalLink aria-hidden="true" className="size-3.5" />
          </a>
        ) : null}
        <a
          className="inline-flex h-7.5 items-center justify-center gap-1.5 rounded-xl border border-border bg-background/90 px-2.5 text-xs font-medium text-foreground transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          download={item.title}
          href={item.downloadUrl}
          rel="noopener noreferrer"
          target="_blank"
        >
          <FileDown aria-hidden="true" className="size-3.5" />
          <span>{item.downloadLabel ?? "下载"}</span>
        </a>
        {showWindowControls ? (
          <>
            <Button
              aria-label={expanded ? "还原预览宽度" : "加宽预览侧边栏"}
              className="hidden rounded-lg text-muted-foreground hover:text-foreground lg:inline-flex"
              onClick={onToggleExpand}
              size="icon-xs"
              title={expanded ? "还原宽度" : "加宽面板"}
              type="button"
              variant="ghost"
            >
              {expanded ? <Minimize2 aria-hidden="true" className="size-3.5" /> : <Maximize2 aria-hidden="true" className="size-3.5" />}
            </Button>
            <Button
              aria-label="关闭预览侧边栏"
              className="rounded-lg text-muted-foreground hover:text-foreground"
              onClick={onClose}
              size="icon-xs"
              title="关闭预览 (Esc)"
              type="button"
              variant="ghost"
            >
              <X aria-hidden="true" className="size-3.5" />
            </Button>
          </>
        ) : null}
      </div>
    </header>
  );
}

function iconMetaForKind(kind: PreviewKind) {
  if (kind === "image") {
    return {
      Icon: FileImage,
      tint: "border-rose-500/25 bg-rose-500/12 text-rose-500",
    };
  }
  if (kind === "html" || kind === "text") {
    return {
      Icon: FileCode2,
      tint: "border-indigo-500/25 bg-indigo-500/12 text-indigo-500",
    };
  }
  return {
    Icon: FileText,
    tint: "border-primary/25 bg-primary-soft text-primary",
  };
}
