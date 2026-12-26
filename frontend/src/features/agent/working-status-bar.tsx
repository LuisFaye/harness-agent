import {
  AlertTriangle,
  CheckCircle2,
  CircleDot,
  LoaderCircle,
  PauseCircle,
} from "lucide-react";

import type { RunProjection } from "@/lib/stream/run-projection";
import { cn } from "@/lib/utils";

interface WorkingStatusBarProps {
  projection: RunProjection | null;
}

const phaseLabels: Record<string, string> = {
  preparing: "准备任务",
  executing: "执行任务",
  evaluating: "评估结果",
  responding: "生成回答",
  waiting_input: "等待补充",
  waiting_confirmation: "等待确认",
  completed: "已完成",
  failed: "执行失败",
  cancelled: "已取消",
};

export function WorkingStatusBar({ projection }: WorkingStatusBarProps) {
  if (!projection || projection.status === "idle") {
    return null;
  }
  const state = projection.workingState;
  const budget = state?.budget;
  const phase = state?.phase ?? projection.status;
  const label = phaseLabels[phase] ?? "处理中";
  const action = state?.current_action || statusAction(projection.status);
  const Icon = statusIcon(projection.status);
  const isLive = projection.status === "running" || projection.status === "responding";

  return (
    <section
      aria-live="polite"
      className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-white/70 bg-white/68 px-4 py-2 text-xs shadow-2xs backdrop-blur-xl transition-colors dark:border-slate-700/50 dark:bg-slate-900/62"
    >
      <div className="flex min-w-0 flex-1 items-center gap-2.5">
        <span
          className={cn(
            "inline-flex shrink-0 items-center gap-1.5 rounded-full px-2.5 py-0.5 font-medium shadow-2xs",
            isLive
              ? "border border-sky-500/30 bg-sky-500/12 text-primary"
              : projection.status === "completed"
                ? "border border-emerald-500/25 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                : projection.status === "failed"
                  ? "border border-rose-500/25 bg-rose-500/10 text-rose-700 dark:text-rose-300"
                  : "border border-border/70 bg-background/80 text-muted-foreground",
          )}
        >
          <Icon
            aria-hidden="true"
            className={cn("size-3.5", isLive && "animate-spin text-primary")}
          />
          <span className="font-semibold">{label}</span>
        </span>
        <span className="min-w-0 truncate font-medium text-muted-foreground/90">
          {action}
        </span>
      </div>

      <div className="flex shrink-0 items-center gap-2">
        {budget?.tool_calls !== undefined ? (
          <span className="inline-flex items-center rounded-xl border border-white/80 bg-white/75 px-2.5 py-0.5 font-mono text-[11px] text-muted-foreground shadow-2xs dark:border-slate-700/50 dark:bg-slate-800/70">
            工具调用 {budget.tool_calls} 次
            {budget.tool_call_limit === undefined ? null : ` · 上限 ${budget.tool_call_limit} 次`}
          </span>
        ) : null}
        {budget?.elapsed_seconds !== undefined ? (
          <span className="inline-flex items-center rounded-xl border border-white/80 bg-white/75 px-2 py-0.5 font-mono text-[11px] text-muted-foreground shadow-2xs dark:border-slate-700/50 dark:bg-slate-800/70">
            {budget.elapsed_seconds}s
          </span>
        ) : null}
      </div>
    </section>
  );
}

function statusIcon(status: RunProjection["status"]) {
  if (status === "completed") {
    return CheckCircle2;
  }
  if (status === "failed") {
    return AlertTriangle;
  }
  if (status === "waiting_input" || status === "waiting_confirmation") {
    return PauseCircle;
  }
  if (status === "cancel_requested" || status === "cancelled") {
    return CircleDot;
  }
  return LoaderCircle;
}

function statusAction(status: RunProjection["status"]): string {
  return {
    running: "正在理解任务并选择下一步",
    responding: "正在组织最终回答",
    waiting_input: "需要你补充信息后继续",
    waiting_confirmation: "需要你确认高风险操作",
    cancel_requested: "正在等待当前步骤安全停止",
    cancelled: "任务已经停止",
    completed: "任务已完成",
    failed: "任务执行失败",
    idle: "",
  }[status];
}
