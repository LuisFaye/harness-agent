import { Layers } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import type { RunUsage } from "@/lib/api/schemas";
import { cn } from "@/lib/utils";

interface ContextBudget {
  limit_value?: number | null;
  used_value?: number | null;
  total_value?: number | null;
  truncated?: boolean;
}

interface ContextCompression {
  summary_present?: boolean;
  summary_text_preview?: string;
  summarized_message_count?: number;
  summary_source_message_ids?: number[];
  queried_history_rows?: number;
}

interface ContextUsageDialogProps {
  contextObservation: Record<string, unknown> | null;
  usage?: RunUsage | null;
}

export function ContextUsageDialog({
  contextObservation,
}: ContextUsageDialogProps) {
  const rawBudget = contextObservation?.budget;
  const budget = rawBudget && typeof rawBudget === "object" && !Array.isArray(rawBudget)
    ? (rawBudget as ContextBudget)
    : null;
  const rawCompression = contextObservation?.compression;
  const compression = rawCompression && typeof rawCompression === "object" && !Array.isArray(rawCompression)
    ? (rawCompression as ContextCompression)
    : null;
  const limitValue = toFiniteNumber(budget?.limit_value);
  const usedValue = toFiniteNumber(budget?.used_value);
  const percent = limitValue !== null && limitValue > 0 && usedValue !== null
    ? (usedValue / limitValue) * 100
    : null;

  let triggerLabel: string;
  let percentLabel: string;
  if (usedValue === null) {
    triggerLabel = "上下文";
    percentLabel = "加载中";
  } else if (usedValue === 0) {
    triggerLabel = "空闲";
    percentLabel = "0%";
  } else {
    const formattedTokens = formatCompactTokens(usedValue);
    if (percent !== null && percent >= 1) {
      triggerLabel = `${formattedTokens} · ${Math.round(percent)}%`;
      percentLabel = `${Math.round(percent)}%`;
    } else {
      triggerLabel = `${formattedTokens} Token`;
      percentLabel = "<1%";
    }
  }

  const triggerAriaLabel = usedValue === null
    ? "查看会话容量状态"
    : `当前会话已用 ${formatInteger(usedValue)} Token，容量占比 ${percentLabel}`;

  const statusText = percent === null
    ? "正常"
    : percent < 75
      ? "充足"
      : percent < 90
        ? "较多"
        : "接近上限";

  const descriptionText = percent === null || percent < 75
    ? "当前会话长度在正常范围内，无需清理历史消息。"
    : percent < 90
      ? "当前会话较长，如遇响应放缓可考虑开启新会话。"
      : "当前会话已接近容量上限，建议开启新会话以保证最佳体验。";

  const sourceIds = Array.isArray(compression?.summary_source_message_ids)
    ? compression.summary_source_message_ids.slice(-8)
    : [];

  return (
    <Popover>
      <PopoverTrigger
        render={
          <Button
            aria-label={triggerAriaLabel}
            className="composer-context h-[26px] gap-1.5 rounded-[40px] bg-muted/90 py-1 pr-2.5 pl-1.5 text-[11.5px] font-medium text-muted-foreground transition-colors hover:bg-muted hover:text-foreground dark:bg-[#262626] dark:hover:bg-[#333333]"
            title={triggerAriaLabel}
            variant="ghost"
          >
            {percent === null
              ? <Layers aria-hidden="true" className="size-3.5" />
              : <ContextRing percent={percent} />}
            <span className="tabular-nums">{triggerLabel}</span>
          </Button>
        }
      />
      <PopoverContent
        align="end"
        className="liquid-glass w-74 rounded-2xl p-3.5"
        side="top"
        sideOffset={8}
      >
        <div className="space-y-2.5">
          <div className="flex items-center justify-between">
            <span className="text-xs font-semibold text-foreground">会话容量与摘要</span>
            <span
              className={cn(
                "rounded-full px-2 py-0.5 text-[10px] font-medium",
                percent === null || percent < 75
                  ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
                  : percent < 90
                    ? "bg-amber-500/12 text-amber-700 dark:text-amber-300"
                    : "bg-rose-500/12 text-rose-700 dark:text-rose-300",
              )}
            >
              {statusText}
            </span>
          </div>

          <p className="text-[11.5px] leading-relaxed text-muted-foreground">
            {descriptionText}
          </p>

          <div className="space-y-1 pt-0.5">
            <div
              aria-label="会话容量"
              aria-valuemax={100}
              aria-valuemin={0}
              aria-valuenow={percent ? Math.min(100, Math.round(percent)) : 0}
              className="h-1.5 overflow-hidden rounded-full bg-muted"
              role="progressbar"
            >
              <div
                className={cn(
                  "h-full rounded-full transition-all duration-300",
                  percent === null || percent < 75
                    ? "bg-foreground"
                    : percent < 90
                      ? "bg-amber-500"
                      : "bg-rose-500",
                )}
                style={{
                  width: `${Math.max(
                    usedValue && usedValue > 0 ? 3 : 0,
                    Math.min(100, percent ?? 0),
                  )}%`,
                }}
              />
            </div>
            <div className="flex justify-between font-mono text-[10px] text-muted-foreground">
              <span>已用：{usedValue !== null ? `${formatInteger(usedValue)} Token (${percentLabel})` : "未知"}</span>
              <span>上限：{limitValue !== null ? formatCompactTokens(limitValue) : "未知"}</span>
            </div>
          </div>

          {compression?.summary_present ? (
            <div className="space-y-1.5 rounded-lg border border-border bg-muted/40 p-2.5 text-[10.5px]">
              <div className="flex items-center justify-between text-foreground">
                <span className="font-medium">已启用结构化摘要</span>
                <span className="font-mono text-[10px] text-muted-foreground">
                  已压缩 {compression.summarized_message_count ?? 0} 条
                </span>
              </div>
              {compression.summary_text_preview ? (
                <p className="line-clamp-3 leading-relaxed text-muted-foreground">
                  {compression.summary_text_preview}
                </p>
              ) : null}
              {sourceIds.length > 0 ? (
                <div className="flex flex-wrap items-center gap-1 pt-0.5">
                  <span className="text-[10px] text-muted-foreground">来源：</span>
                  {sourceIds.map((id) => (
                    <span
                      className="rounded border border-border bg-card px-1.5 py-0.5 font-mono text-[9.5px] text-foreground"
                      key={id}
                    >
                      #{id}
                    </span>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      </PopoverContent>
    </Popover>
  );
}

function ContextRing({ percent }: { percent: number | null }) {
  const radius = 7.5;
  const circumference = 2 * Math.PI * radius;
  const progress = percent === null ? 0 : Math.max(0, Math.min(1, percent / 100));
  const strokeDashoffset = circumference * (1 - progress);
  const toneClass = percent === null
    ? "stroke-border"
    : percent < 75
      ? "stroke-foreground"
      : percent < 90
        ? "stroke-warning"
        : "stroke-destructive";
  return (
    <svg
      aria-hidden="true"
      className="size-4 shrink-0 [&>circle]:fill-none"
      viewBox="0 0 20 20"
    >
      <circle
        className="stroke-muted-foreground/25"
        cx="10"
        cy="10"
        r={radius}
        strokeWidth="2.2"
      />
      <circle
        className={cn(
          "transition-[stroke-dashoffset] duration-300 motion-reduce:transition-none",
          toneClass,
        )}
        cx="10"
        cy="10"
        r={radius}
        strokeDasharray={circumference}
        strokeDashoffset={strokeDashoffset}
        strokeLinecap="round"
        strokeWidth="2.2"
        transform="rotate(-90 10 10)"
      />
    </svg>
  );
}

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  return null;
}

function formatInteger(value: number): string {
  return new Intl.NumberFormat("zh-CN").format(Math.round(value));
}

function formatCompactTokens(value: number): string {
  const rounded = Math.round(value);
  if (Math.abs(rounded) >= 1_000_000) {
    const inM = rounded / 1_000_000;
    return `${inM.toFixed(inM < 10 ? 1 : 0)}M`;
  }
  if (Math.abs(rounded) >= 1_000) {
    const inK = rounded / 1_000;
    return `${inK.toFixed(inK < 10 ? 1 : 0)}K`;
  }
  return String(rounded);
}
