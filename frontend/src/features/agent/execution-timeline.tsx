import { Collapsible } from "@base-ui/react/collapsible";
import { useState } from "react";

import { useOptionalTheme } from "@/app/theme-provider";
import {
  AgentProgressMinimizeIcon,
  AgentProgressRing,
  AgentProgressStepIcon,
  type AgentProgressStepStatus,
} from "@/components/ui/agent-progress";
import {
  AgentThinkingIndicator,
  useElapsedSeconds,
} from "@/components/ui/agent-thinking";
import { ShimmerText } from "@/components/ui/shimmer-text";
import type { TraceItem } from "@/lib/stream/schemas";
import { cn } from "@/lib/utils";

import {
  buildExecutionViewModels,
  isStepActive,
  toolNarrative,
  type ExecutionViewModel,
  type ToolCallViewModel,
} from "./execution-view-model";

interface ExecutionTimelineProps {
  active: boolean;
  answerStreaming?: boolean;
  items: TraceItem[];
  defaultOpen?: boolean;
  startedAt?: string | null;
  updatedAt?: string | null;
}

export function ExecutionTimeline({
  active,
  answerStreaming = false,
  items,
  defaultOpen = false,
  startedAt = null,
  updatedAt = null,
}: ExecutionTimelineProps) {
  const theme = useOptionalTheme();
  const thinkingVariant = theme?.thinkingVariant ?? "wave";
  const allViewModels = buildExecutionViewModels(items, active)
    .filter((item) => !(item.kind === "tool" && ["final", "citations"].includes(item.tool.key)));
  const hasSubstantiveSteps = allViewModels.some(
    (item) => item.kind === "reasoning" || item.kind === "tool",
  );
  const viewModels = hasSubstantiveSteps
    ? allViewModels.filter((item) => item.kind !== "narrative")
    : allViewModels;

  const isLiveStep = active && !answerStreaming;
  const [open, setOpen] = useState<boolean>(defaultOpen);
  const liveElapsed = useElapsedSeconds(isLiveStep, startedAt);
  const settledDuration = !isLiveStep ? formatSettledDuration(startedAt, updatedAt) : null;

  if (!allViewModels.length && !isLiveStep) {
    return null;
  }

  const summaryText = buildTimelineSummary(allViewModels, active, answerStreaming);
  const liveSnippet = isLiveStep && !open ? extractLiveThoughtSnippet(allViewModels) : "";
  const hasError = viewModels.some((item) => item.kind === "tool" && item.tool.state === "error");
  const canExpand = viewModels.length > 0;

  const totalStepCount = viewModels.length;
  const completedStepCount = viewModels.filter((item) => !isStepActive(item)).length;
  const progressRatio = totalStepCount > 0 ? completedStepCount / totalStepCount : 0;

  if (!canExpand) {
    return (
      <section aria-label="执行过程" className="execution-progress mb-2.5">
        <div
          aria-label={`思考过程：${summaryText}`}
          className="inline-flex max-w-full items-center gap-2.5 px-1 py-0.5 text-[13px] font-medium text-muted-foreground"
          role="status"
        >
          <AgentThinkingIndicator variant={thinkingVariant} />
          <span className="execution-ticker-text truncate" key={summaryText}>
            <ShimmerText>{summaryText}</ShimmerText>
          </span>
          <span className="shrink-0 font-mono text-[11.5px] font-normal text-(--text-tertiary) tabular-nums">
            {liveElapsed.toFixed(1)}s
          </span>
        </div>
      </section>
    );
  }

  return (
    <section aria-label="执行过程" className="execution-progress mb-3">
      <Collapsible.Root
        className="group/timeline w-full max-w-[540px] overflow-hidden rounded-2xl border border-border bg-card shadow-(--shadow-card) transition-colors duration-200"
        onOpenChange={setOpen}
        open={open}
      >
        <Collapsible.Trigger
          aria-label={`思考过程：${summaryText}`}
          className={cn(
            "flex min-h-[42px] w-full items-center justify-between gap-3 px-3 py-2 text-left text-[13px] font-medium transition-colors outline-none",
            "text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring",
          )}
        >
          <span className="flex min-w-0 items-center gap-2.5">
            {isLiveStep ? (
              <AgentProgressRing
                indeterminate={progressRatio === 0}
                ratio={progressRatio}
                size={16}
                strokeWidth={2.4}
              />
            ) : (
              <AgentProgressStepIcon status={hasError ? "failed" : "completed"} />
            )}
            <span className="execution-ticker-text shrink-0" key={summaryText}>
              {isLiveStep ? (
                <ShimmerText>{summaryText}</ShimmerText>
              ) : (
                <span className="text-foreground/85">{summaryText}</span>
              )}
            </span>
            {liveSnippet ? (
              <span className="execution-ticker-text hidden min-w-0 flex-1 truncate text-xs font-normal text-(--text-tertiary) sm:inline">
                · {liveSnippet}
              </span>
            ) : null}
          </span>

          <span className="flex shrink-0 items-center gap-2">
            {isLiveStep ? (
              <span className="font-mono text-[11px] font-normal text-(--text-tertiary) tabular-nums">
                {liveElapsed.toFixed(1)}s
              </span>
            ) : settledDuration ? (
              <span className="font-mono text-[11px] font-normal text-(--text-tertiary) tabular-nums">
                {settledDuration}
              </span>
            ) : null}
            <AgentProgressMinimizeIcon
              className="opacity-85 transition-opacity group-hover/timeline:opacity-100"
              minimized={!open}
            />
          </span>
        </Collapsible.Trigger>

        <Collapsible.Panel className="execution-panel">
          <div className="border-t border-border/70 px-2.5 py-2.5">
            <ol
              aria-live={active ? "polite" : undefined}
              className="flex flex-col gap-1.5"
            >
              {viewModels.map((item, index) => (
                <ExecutionStreamStep index={index} item={item} key={streamKey(item)} />
              ))}
            </ol>
          </div>
        </Collapsible.Panel>
      </Collapsible.Root>
    </section>
  );
}

function formatSettledDuration(startedAt: string | null, updatedAt: string | null): string | null {
  if (!startedAt || !updatedAt) return null;
  const start = Date.parse(startedAt);
  const end = Date.parse(updatedAt);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return null;
  return `${((end - start) / 1000).toFixed(1)}s`;
}

function buildTimelineSummary(
  viewModels: ExecutionViewModel[],
  active: boolean,
  answerStreaming: boolean,
): string {
  if (active && !answerStreaming) {
    const activeItem = [...viewModels].reverse().find(isStepActive);
    if (activeItem) {
      if (activeItem.kind === "reasoning") {
        return activeItem.reasoning.summary;
      }
      if (activeItem.kind === "tool") {
        return `正在${toolNarrative(activeItem.tool)}`;
      }
      return activeItem.narrative.text;
    }
    return viewModels.length ? "正在整理信息…" : "正在思考…";
  }

  const toolCount = viewModels.filter((item) => item.kind === "tool").length;
  const hasReasoning = viewModels.some((item) => item.kind === "reasoning");
  if (hasReasoning && toolCount > 0) {
    return `已思考 · ${toolCount} 步`;
  }
  if (toolCount > 0) {
    return `已完成 ${toolCount} 步`;
  }
  return "已思考";
}

function extractLiveThoughtSnippet(viewModels: ExecutionViewModel[]): string {
  for (let i = viewModels.length - 1; i >= 0; i -= 1) {
    const item = viewModels[i];
    if (item?.kind === "reasoning" && item.reasoning.content) {
      const lines = item.reasoning.content
        .split(/\r?\n/)
        .map((line) => line.replace(/^[#>*-\s]+/, "").trim())
        .filter(Boolean);
      const lastLine = lines.at(-1);
      if (lastLine) {
        return lastLine.slice(0, 48);
      }
    }
  }
  return "";
}

function ExecutionStreamStep({
  item,
  index,
}: {
  item: ExecutionViewModel;
  index: number;
}) {
  if (item.kind === "reasoning") {
    return <ReasoningStreamStep index={index} item={item} />;
  }
  if (item.kind === "narrative") {
    const isRunning = item.narrative.isStreaming;
    return (
      <li
        className={cn(
          "animate-ui-enter flex min-h-8 items-center gap-2 rounded-full px-2.5 py-1 text-[13px] font-medium",
          isRunning ? "border border-border bg-card shadow-2xs dark:bg-[#2c2c2c]" : "px-1.5",
        )}
        style={{ animationDelay: `${index * 35}ms` }}
      >
        <AgentProgressStepIcon status={isRunning ? "running" : "completed"} />
        <span className="min-w-0 truncate">
          {isRunning ? (
            <ShimmerText>{item.narrative.text}</ShimmerText>
          ) : (
            <span className="relative inline-block text-muted-foreground">
              {item.narrative.text}
              <span
                aria-hidden="true"
                className="agent-progress-strike absolute top-1/2 right-0 left-0 h-px origin-left bg-current"
              />
            </span>
          )}
        </span>
      </li>
    );
  }
  return <ToolStreamStep index={index} item={item.tool} />;
}

function ReasoningStreamStep({
  item,
  index,
}: {
  item: Extract<ExecutionViewModel, { kind: "reasoning" }>;
  index: number;
}) {
  const reasoning = item.reasoning;
  const isRunning = reasoning.isStreaming;
  const content = reasoning.content || "暂无可公开的分析摘要。";
  const stepTitle = reasoning.summary || (isRunning ? "正在思考" : "深度思考");

  return (
    <li
      className={cn(
        "animate-ui-enter rounded-2xl px-2 py-1.5 transition-colors",
        isRunning && "border border-border bg-muted/35 px-2.5 py-2",
      )}
      style={{ animationDelay: `${index * 35}ms` }}
    >
      <div className="flex items-center gap-2">
        <AgentProgressStepIcon status={isRunning ? "running" : "completed"} />
        <span className="text-[13px] font-medium">
          {isRunning ? (
            <ShimmerText>{stepTitle}</ShimmerText>
          ) : (
            <span className="relative inline-block text-muted-foreground">
              {stepTitle}
              <span
                aria-hidden="true"
                className="agent-progress-strike absolute top-1/2 right-0 left-0 h-px origin-left bg-current"
              />
            </span>
          )}
        </span>
      </div>
      <div className="mt-1.5 ml-[23px] max-h-36 overflow-y-auto rounded-xl border border-border/70 bg-muted/35 px-2.5 py-2 text-[12px] leading-[1.62] text-muted-foreground">
        <p className="whitespace-pre-wrap">{content}</p>
      </div>
    </li>
  );
}

function ToolStreamStep({
  item,
  index,
}: {
  item: ToolCallViewModel;
  index: number;
}) {
  const active = item.state === "running";
  const isError = item.state === "error";
  const isDone = !active && !isError;
  const label = toolNarrative(item);
  const errorText = isError && item.error ? String(item.error) : null;
  const iconStatus: AgentProgressStepStatus = active
    ? "running"
    : isError
      ? "failed"
      : "completed";

  return (
    <li
      className={cn(
        "animate-ui-enter flex min-h-8 items-center gap-2 rounded-full transition-colors",
        active
          ? "border border-border bg-card px-2.5 py-1 shadow-2xs dark:bg-[#2c2c2c]"
          : "px-1.5 py-1",
      )}
      style={{ animationDelay: `${index * 35}ms` }}
    >
      <AgentProgressStepIcon status={iconStatus} />
      <div className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2 gap-y-0.5 text-[13px] font-medium">
        {active ? (
          <ShimmerText>{label}</ShimmerText>
        ) : isDone ? (
          <span className="relative inline-block text-muted-foreground">
            {label}
            <span
              aria-hidden="true"
              className="agent-progress-strike absolute top-1/2 right-0 left-0 h-px origin-left bg-current"
            />
          </span>
        ) : (
          <span className="text-destructive">{label}</span>
        )}
        {errorText ? (
          <span className="text-xs font-normal text-destructive/80">· {errorText}</span>
        ) : null}
      </div>
    </li>
  );
}

function streamKey(item: ExecutionViewModel): string {
  if (item.kind === "reasoning") {
    return item.reasoning.key;
  }
  if (item.kind === "narrative") {
    return item.narrative.key;
  }
  return item.tool.key;
}
