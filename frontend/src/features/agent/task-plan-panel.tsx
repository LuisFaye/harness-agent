import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  Clock,
  Layers,
  ListPlus,
  LoaderCircle,
  RotateCcw,
  Send,
  ShieldAlert,
  Sparkles,
  Square,
  X,
} from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import type { TaskRecord, TaskStepRecord } from "@/lib/api/tasks";
import { cn } from "@/lib/utils";

interface TaskPlanPanelProps {
  task: TaskRecord;
  defaultOpen?: boolean;
  pendingAction?: boolean;
  onAmend?: (content: string) => void;
  onQueue?: (content: string) => void;
  onCancelQueued?: (instructionId: string) => void;
  onRetryStep?: (stepId: string) => void;
  onStopTask?: () => void;
}

const TASK_STATUS_META: Record<string, { label: string; className: string }> = {
  queued: { label: "排队中", className: "border-slate-400/30 bg-slate-500/10 text-slate-700 dark:text-slate-300" },
  running: { label: "执行中", className: "border-sky-500/30 bg-sky-500/12 text-sky-700 dark:text-sky-300" },
  waiting_input: { label: "等待补充", className: "border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-amber-300" },
  waiting_confirmation: { label: "等待确认", className: "border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-amber-300" },
  paused: { label: "已暂停", className: "border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-amber-300" },
  needs_verification: { label: "待核实", className: "border-violet-500/30 bg-violet-500/12 text-violet-700 dark:text-violet-300" },
  completed: { label: "已完成", className: "border-emerald-500/30 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300" },
  failed: { label: "未完成", className: "border-rose-500/30 bg-rose-500/12 text-rose-700 dark:text-rose-300" },
  cancelled: { label: "已取消", className: "border-slate-400/30 bg-slate-500/10 text-slate-600 dark:text-slate-400" },
};

export function TaskPlanPanel({
  task,
  defaultOpen = true,
  pendingAction = false,
  onAmend,
  onQueue,
  onCancelQueued,
  onRetryStep,
  onStopTask,
}: TaskPlanPanelProps) {
  const [open, setOpen] = useState(defaultOpen);
  const [inputMode, setInputMode] = useState<"amend" | "queue">("amend");
  const [draft, setDraft] = useState("");

  const completedCount = task.steps.filter((s) => s.status === "completed").length;
  const totalCount = task.steps.length;
  const progressPct = totalCount > 0 ? Math.round((completedCount / totalCount) * 100) : 0;
  const statusMeta = TASK_STATUS_META[task.status] ?? TASK_STATUS_META.running!;
  const queuedItems = task.instructions.filter((i) => i.kind === "queue" && i.status === "pending");

  function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    const text = draft.trim();
    if (!text) return;
    if (inputMode === "amend") {
      onAmend?.(text);
    } else {
      onQueue?.(text);
    }
    setDraft("");
  }

  return (
    <section
      aria-label="任务计划与步骤面板"
      className="rounded-2xl border border-white/85 bg-white/78 shadow-sm shadow-sky-500/8 backdrop-blur-xl transition-all dark:border-slate-700/55 dark:bg-slate-900/72"
    >
      {/* 头部摘要栏 */}
      <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
        <button
          aria-expanded={open}
          className="flex min-w-0 flex-1 items-center gap-2.5 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-xl"
          onClick={() => setOpen((v) => !v)}
          type="button"
        >
          <span className="grid size-8 shrink-0 place-items-center rounded-xl border border-sky-400/30 bg-sky-500/12 text-primary">
            <Layers aria-hidden="true" className="size-4" />
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="truncate text-xs font-semibold text-foreground">{task.original_goal}</span>
              <span className="rounded-full border border-sky-400/25 bg-sky-500/8 px-2 py-0.5 font-mono text-[10px] font-medium text-primary">
                计划 v{task.plan_version}
              </span>
              <span className={cn("rounded-full border px-2 py-0.5 text-[10px] font-medium", statusMeta.className)}>
                {statusMeta.label}
              </span>
            </div>
            <div className="mt-1 flex items-center gap-2 text-[11px] text-muted-foreground">
              <div className="h-1.5 w-24 overflow-hidden rounded-full bg-muted/70">
                <div
                  className="h-full rounded-full bg-primary transition-all duration-300"
                  style={{ width: `${progressPct}%` }}
                />
              </div>
              <span className="font-mono text-[10.5px]">
                {completedCount}/{totalCount} 步骤
              </span>
              <span aria-hidden="true" className="opacity-40">·</span>
              <span className="font-mono text-[10.5px]">
                调用 {task.budget.used_tool_calls}/{task.budget.max_tool_calls}
              </span>
            </div>
          </div>
          {open ? (
            <ChevronDown aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
          ) : (
            <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
          )}
        </button>

        {onStopTask && !["completed", "failed", "cancelled"].includes(task.status) ? (
          <Button
            className="h-7.5 rounded-xl px-2.5 text-[11px]"
            disabled={pendingAction}
            onClick={onStopTask}
            size="xs"
            type="button"
            variant="outline"
          >
            <Square aria-hidden="true" className="size-3" />
            停止并调整
          </Button>
        ) : null}
      </div>

      {open ? (
        <div className="space-y-3 border-t border-border/50 px-4 py-3.5">
          {/* 阻碍与下一步提示 */}
          {task.blocker ? (
            <div
              className="flex items-start gap-2 rounded-xl border border-amber-500/30 bg-amber-50/75 px-3 py-2 text-xs text-amber-900 dark:border-amber-500/25 dark:bg-amber-950/30 dark:text-amber-200"
              role="status"
            >
              <AlertTriangle aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 text-amber-600" />
              <div className="space-y-0.5">
                <p className="font-medium">{task.blocker}</p>
                {task.next_action ? <p className="text-[11px] opacity-85">下一步：{task.next_action}</p> : null}
              </div>
            </div>
          ) : null}

          {/* 计划变更记录 */}
          {task.plan_change_notes.length > 0 ? (
            <div className="rounded-xl border border-sky-400/20 bg-sky-50/60 px-3 py-2 text-[11px] text-sky-900/90 dark:bg-sky-950/25 dark:text-sky-100/85">
              <div className="mb-1 flex items-center gap-1.5 font-medium text-primary">
                <Sparkles aria-hidden="true" className="size-3" />
                最新修订口径
              </div>
              <ul className="space-y-0.5">
                {task.plan_change_notes.slice(-2).map((note, idx) => (
                  <li key={idx}>{note}</li>
                ))}
              </ul>
            </div>
          ) : null}

          {/* 步骤列表 */}
          <ol className="space-y-2">
            {task.steps.map((step, index) => (
              <StepRow
                index={index}
                key={step.step_id}
                onRetryStep={onRetryStep}
                pendingAction={pendingAction}
                step={step}
              />
            ))}
          </ol>

          {/* 排队中的独立后续问题 */}
          {queuedItems.length > 0 ? (
            <div className="space-y-1.5 rounded-xl border border-border/60 bg-muted/35 p-2.5">
              <p className="flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground">
                <ListPlus aria-hidden="true" className="size-3.5 text-primary" />
                排队中的后续请求（不混入当前计划）
              </p>
              <ul className="space-y-1">
                {queuedItems.map((inst) => (
                  <li
                    className="flex items-center justify-between gap-2 rounded-lg bg-background/80 px-2.5 py-1.5 text-xs"
                    key={inst.instruction_id}
                  >
                    <span className="min-w-0 truncate text-foreground">{inst.content}</span>
                    {onCancelQueued ? (
                      <Button
                        aria-label={`取消排队：${inst.content}`}
                        className="size-6 shrink-0 rounded-lg text-muted-foreground hover:text-destructive"
                        onClick={() => onCancelQueued(inst.instruction_id)}
                        size="icon-xs"
                        type="button"
                        variant="ghost"
                      >
                        <X aria-hidden="true" className="size-3" />
                      </Button>
                    ) : null}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {/* 执行中立即补充 / 排队发送输入条 */}
          {onAmend || onQueue ? (
            <form className="space-y-2 pt-1" onSubmit={handleSubmit}>
              <div className="flex items-center gap-1.5">
                {onAmend ? (
                  <button
                    className={cn(
                      "rounded-lg px-2.5 py-1 text-[11px] font-medium transition-all",
                      inputMode === "amend"
                        ? "bg-primary text-primary-foreground shadow-xs"
                        : "bg-muted/60 text-muted-foreground hover:text-foreground",
                    )}
                    onClick={() => setInputMode("amend")}
                    type="button"
                  >
                    立即补充要求
                  </button>
                ) : null}
                {onQueue ? (
                  <button
                    className={cn(
                      "rounded-lg px-2.5 py-1 text-[11px] font-medium transition-all",
                      inputMode === "queue"
                        ? "bg-primary text-primary-foreground shadow-xs"
                        : "bg-muted/60 text-muted-foreground hover:text-foreground",
                    )}
                    onClick={() => setInputMode("queue")}
                    type="button"
                  >
                    排队发送下个问题
                  </button>
                ) : null}
              </div>
              <div className="flex items-center gap-2">
                <input
                  aria-label={inputMode === "amend" ? "向当前任务补充要求" : "排队发送独立问题"}
                  className="h-9 min-w-0 flex-1 rounded-xl border border-border/75 bg-background/85 px-3 text-xs outline-none transition-all focus:border-primary/60 focus:ring-2 focus:ring-primary/20"
                  onChange={(e) => setDraft(e.target.value)}
                  placeholder={
                    inputMode === "amend"
                      ? "例如：只算华东区，仅重做受影响汇总步骤..."
                      : "输入下一个独立问题，将持久化排队等待..."
                  }
                  type="text"
                  value={draft}
                />
                <Button
                  className="h-9 rounded-xl px-3 text-xs"
                  disabled={pendingAction || !draft.trim()}
                  type="submit"
                >
                  <Send aria-hidden="true" className="size-3.5" />
                  {inputMode === "amend" ? "补充" : "排队"}
                </Button>
              </div>
            </form>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

function StepRow({
  step,
  index,
  pendingAction,
  onRetryStep,
}: {
  step: TaskStepRecord;
  index: number;
  pendingAction: boolean;
  onRetryStep?: ((stepId: string) => void) | undefined;
}) {
  const icon =
    step.status === "completed" ? (
      <CheckCircle2 aria-hidden="true" className="size-4 text-emerald-600 dark:text-emerald-400" />
    ) : step.status === "running" ? (
      <LoaderCircle aria-hidden="true" className="size-4 animate-spin text-primary" />
    ) : step.status === "failed" ? (
      <AlertTriangle aria-hidden="true" className="size-4 text-rose-600 dark:text-rose-400" />
    ) : step.status === "needs_verification" ? (
      <ShieldAlert aria-hidden="true" className="size-4 text-violet-600 dark:text-violet-400" />
    ) : step.status === "invalidated" ? (
      <Clock aria-hidden="true" className="size-4 text-amber-600 dark:text-amber-400" />
    ) : (
      <Circle aria-hidden="true" className="size-4 text-muted-foreground/50" />
    );

  const canRetry = onRetryStep && ["failed", "invalidated", "needs_verification"].includes(step.status);

  return (
    <li className="rounded-xl border border-border/55 bg-background/70 px-3 py-2.5 transition-colors hover:border-primary/25">
      <div className="flex items-start justify-between gap-2.5">
        <div className="flex min-w-0 flex-1 items-start gap-2.5">
          <span className="mt-0.5 shrink-0">{icon}</span>
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="font-mono text-[10px] text-muted-foreground">#{index + 1}</span>
              <span className="text-xs font-medium text-foreground">{step.title}</span>
              {step.status === "invalidated" ? (
                <span className="rounded-full bg-amber-500/12 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                  口径已变 · 待重算
                </span>
              ) : null}
            </div>
            {step.output_summary ? (
              <p className="text-[11px] leading-relaxed text-muted-foreground">{step.output_summary}</p>
            ) : null}
            {step.error_message ? (
              <p className="text-[11px] leading-relaxed text-rose-600 dark:text-rose-400">{step.error_message}</p>
            ) : null}
            {step.evidence_refs.length > 0 ? (
              <div className="flex flex-wrap gap-1 pt-0.5">
                {step.evidence_refs.map((ref) => (
                  <span
                    className="rounded-md border border-sky-400/20 bg-sky-500/8 px-1.5 py-0.5 font-mono text-[9.5px] text-primary"
                    key={ref}
                  >
                    {ref}
                  </span>
                ))}
              </div>
            ) : null}
          </div>
        </div>
        {canRetry ? (
          <Button
            aria-label={`重试步骤：${step.title}`}
            className="h-7 shrink-0 rounded-lg px-2 text-[11px]"
            disabled={pendingAction}
            onClick={() => onRetryStep(step.step_id)}
            size="xs"
            type="button"
            variant="outline"
          >
            <RotateCcw aria-hidden="true" className="size-3" />
            重试此步骤
          </Button>
        ) : null}
      </div>
    </li>
  );
}
