import {
  AlertTriangle,
  Bot,
  CheckCircle2,
  Circle,
  FileSearch,
  ListPlus,
  LoaderCircle,
  Pause,
  Play,
  RotateCcw,
  Send,
  ShieldAlert,
  Sparkles,
  Square,
  X,
} from "lucide-react";
import { useEffect, useState } from "react";

import {
  AgentProgressArrowIcon,
  AgentProgressMinimizeIcon,
  AgentProgressRing,
  AgentProgressStepIcon,
  type AgentProgressStepStatus,
} from "@/components/ui/agent-progress";
import { Button } from "@/components/ui/button";
import type { TaskMemberSummary, TaskRecord, TaskStepRecord } from "@/lib/api/tasks";
import { cn } from "@/lib/utils";

interface TaskPlanPanelProps {
  task: TaskRecord;
  defaultOpen?: boolean;
  pendingAction?: boolean;
  actionError?: string | null | undefined;
  canPauseTask?: boolean;
  canResumeTask?: boolean;
  resumeLabel?: string;
  resumeDisabled?: boolean;
  resumeHint?: string;
  onPauseTask?: () => void;
  onResumeTask?: (() => void) | undefined;
  onAmend?: (content: string) => void;
  onQueue?: (content: string) => void;
  onCancelQueued?: (instructionId: string) => void;
  onRetryStep?: (stepId: string) => void;
  onStopTask?: () => void;
  onDecideConfirmation?: (confirmationId: string, approved: boolean) => void;
  onInspectMember?: (memberRunId: string) => void;
  onCancelMember?: (memberRunId: string) => void;
}

const TASK_STATUS_META: Record<string, { label: string; className: string }> = {
  queued: { label: "排队中", className: "border-border bg-muted text-muted-foreground" },
  running: { label: "执行中", className: "border-primary/25 bg-primary-soft text-primary" },
  waiting_input: { label: "等待补充", className: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300" },
  waiting_confirmation: { label: "等待确认", className: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300" },
  paused: { label: "已暂停", className: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300" },
  needs_verification: { label: "待核实", className: "border-violet-500/30 bg-violet-500/10 text-violet-700 dark:text-violet-300" },
  completed: { label: "已完成", className: "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300" },
  failed: { label: "未完成", className: "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300" },
  cancelled: { label: "已取消", className: "border-border bg-muted text-muted-foreground" },
};

export function TaskPlanPanel({
  task,
  defaultOpen = true,
  pendingAction = false,
  actionError = null,
  canPauseTask = false,
  canResumeTask = false,
  resumeLabel = "继续执行任务",
  resumeDisabled = false,
  resumeHint = "",
  onPauseTask,
  onResumeTask,
  onAmend,
  onQueue,
  onCancelQueued,
  onRetryStep,
  onStopTask,
  onDecideConfirmation,
  onInspectMember,
  onCancelMember,
}: TaskPlanPanelProps) {
  const [open, setOpen] = useState(defaultOpen);
  const [inputMode, setInputMode] = useState<"amend" | "queue">("amend");
  const [draft, setDraft] = useState("");
  const needsAttention = ["waiting_confirmation", "waiting_input", "paused", "failed", "needs_verification"].includes(task.status);

  useEffect(() => {
    if (needsAttention) {
      setOpen(true);
    }
  }, [needsAttention]);

  const completedCount = task.verified_step_count ?? task.steps.filter((s) => s.status === "completed").length;
  const totalCount = task.required_step_count ?? task.steps.length;
  const remainingCount = Math.max(0, totalCount - completedCount);
  const progressRatio = totalCount > 0 ? completedCount / totalCount : 0;
  const isTaskActive = task.status === "running" || task.status === "queued";
  const isTaskCompleted = task.status === "completed";
  const activeRunningStep = task.steps.find((s) => s.status === "running");

  const statusMeta = TASK_STATUS_META[task.status] ?? TASK_STATUS_META.running!;
  const queuedItems = task.instructions.filter((i) => i.kind === "queue" && i.status === "pending");
  const pendingConfirmations = (task.confirmations ?? []).filter((c) => c.status === "pending");
  const memberRuns = task.member_runs ?? [];
  const allowedActions = task.allowed_actions;
  const canStop = allowedActions
    ? allowedActions.includes("cancel")
    : !["completed", "failed", "cancelled"].includes(task.status);
  const canAmend = allowedActions
    ? allowedActions.includes("amend")
    : !["completed", "failed", "cancelled"].includes(task.status);
  const canQueue = allowedActions
    ? allowedActions.includes("queue")
    : !["completed", "failed", "cancelled"].includes(task.status);
  const canCancelMember = allowedActions ? allowedActions.includes("cancel_member") : false;
  const isTeamTask = Boolean(task.execution_kind?.startsWith("team_") || memberRuns.length > 0);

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
      className="overflow-hidden rounded-2xl border border-border bg-card shadow-(--shadow-card) transition-all duration-200"
    >
      {/* BoardUI AgentProgress 风格紧凑头部：持久化圆形进度环 + 状态计数 + 最小化切换 */}
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5">
        <button
          aria-expanded={open}
          className="group flex min-w-0 flex-1 items-center gap-2.5 rounded-lg text-left outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={() => setOpen((v) => !v)}
          type="button"
        >
          {isTaskCompleted ? (
            <AgentProgressStepIcon status="completed" />
          ) : task.status === "failed" ? (
            <AgentProgressStepIcon status="failed" />
          ) : (
            <AgentProgressRing
              indeterminate={isTaskActive && progressRatio === 0}
              ratio={progressRatio}
              size={16}
              strokeWidth={2.4}
            />
          )}

          <div className="min-w-0 flex-1">
            {!open && activeRunningStep ? (
              <div className="flex min-w-0 items-center gap-1.5 overflow-hidden">
                <span
                  className="agent-progress-counter shrink-0 text-xs font-medium text-muted-foreground tabular-nums"
                  key={remainingCount}
                >
                  还剩 {remainingCount} 步
                </span>
                <AgentProgressArrowIcon className="shrink-0 text-(--agent-progress-icon)" />
                <span className="min-w-0 flex-1 truncate text-xs font-medium group-hover:[mask-image:linear-gradient(to_right,#000_0%,#000_72%,transparent_96%)]">
                  <span className="agent-progress-loading-text inline-block">
                    {activeRunningStep.title}
                  </span>
                </span>
              </div>
            ) : (
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="max-w-[240px] truncate text-[13px] font-medium text-foreground sm:max-w-[330px]">
                  {task.original_goal}
                </span>
                <span className={cn("rounded-full border px-1.5 py-0.2 text-[10px] font-medium", statusMeta.className)}>
                  {statusMeta.label}
                </span>
                <span
                  className="agent-progress-counter font-mono text-[11px] text-muted-foreground tabular-nums"
                  key={`${completedCount}/${totalCount}`}
                >
                  {completedCount}/{totalCount} 步骤
                </span>
                <span className="hidden rounded-md border border-border bg-muted/60 px-1.5 py-0.2 font-mono text-[10px] text-muted-foreground sm:inline">
                  计划 v{task.plan_version}
                </span>
                {isTeamTask ? (
                  <span className="hidden rounded-md border border-border bg-muted/60 px-1.5 py-0.2 text-[10px] font-medium text-foreground sm:inline">
                    {task.execution_kind === "team_parallel"
                      ? "受控并行协作"
                      : task.team_mode === "tasks"
                        ? "动态任务协作"
                        : "多成员核对"}
                  </span>
                ) : null}
              </div>
            )}
          </div>
          <AgentProgressMinimizeIcon
            className="shrink-0 opacity-85 transition-opacity group-hover:opacity-100"
            minimized={!open}
          />
        </button>

        <div className="flex shrink-0 items-center gap-1">
          {canPauseTask && onPauseTask ? (
            <Button
              className="h-6.5 rounded-lg px-2 text-[11px]"
              disabled={pendingAction || task.pause_requested}
              onClick={onPauseTask}
              size="xs"
              type="button"
              variant="ghost"
            >
              <Pause aria-hidden="true" className="size-3" />
              {task.pause_requested ? "正在暂停" : "暂停并保留进度"}
            </Button>
          ) : null}
          {canResumeTask && onResumeTask ? (
            <Button
              className="h-6.5 rounded-lg px-2.5 text-[11px]"
              disabled={resumeDisabled}
              onClick={onResumeTask}
              size="xs"
              type="button"
              variant="default"
            >
              <Play aria-hidden="true" className="size-3" />
              {resumeLabel}
            </Button>
          ) : null}
          {onStopTask && canStop ? (
            <Button
              className="h-6.5 rounded-lg px-2 text-[11px] text-muted-foreground hover:text-foreground"
              disabled={pendingAction}
              onClick={onStopTask}
              size="xs"
              type="button"
              variant="ghost"
            >
              <Square aria-hidden="true" className="size-3" />
              停止并调整
            </Button>
          ) : null}
        </div>
      </div>

      {/* 折叠态下若有协作成员，只展示一行极简成员标签（便于直接点“查看依据”） */}
      {!open && memberRuns.length > 0 ? (
        <div className="flex flex-wrap items-center gap-1.5 border-t border-border/70 px-3 py-1.5 text-[11px]">
          {memberRuns.map((member) => (
            <div
              className="inline-flex items-center gap-1.5 rounded-full border border-border bg-muted/40 px-2.5 py-0.5"
              key={member.member_run_id}
            >
              {member.state === "completed" ? (
                <CheckCircle2 aria-hidden="true" className="size-3 text-emerald-600 dark:text-emerald-400" />
              ) : member.state === "running" || member.state === "pending_review" ? (
                <LoaderCircle aria-hidden="true" className="size-3 animate-spin text-primary" />
              ) : member.state === "failed" ? (
                <AlertTriangle aria-hidden="true" className="size-3 text-rose-600 dark:text-rose-400" />
              ) : (
                <Circle aria-hidden="true" className="size-3 text-muted-foreground/50" />
              )}
              <span className="font-medium text-foreground">{member.display_name}</span>
              {onInspectMember && member.member_run_id ? (
                <button
                  className="text-[10.5px] font-medium text-primary hover:underline"
                  onClick={() => onInspectMember(member.member_run_id)}
                  type="button"
                >
                  {member.evidence_refs.length > 0 ? "查看依据" : "详情"}
                </button>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}

      {open ? (
        <div className="max-h-[40vh] space-y-2.5 overflow-y-auto border-t border-border/70 px-3 py-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2 px-1 text-[11px] text-muted-foreground">
            <span className="inline-flex items-center gap-2">
              {isTaskCompleted ? (
                <span>全部步骤已完成</span>
              ) : (
                <span className="tabular-nums">还剩 {remainingCount} 步</span>
              )}
              <span className="text-border">·</span>
              <span className="font-mono text-[10.5px] tabular-nums">
                调用 {task.budget.used_tool_calls}/{task.budget.max_tool_calls}
              </span>
            </span>
            {canResumeTask && resumeHint ? (
              <span className="truncate text-[11px] text-muted-foreground">{resumeHint}</span>
            ) : null}
          </div>

          {actionError ? (
            <div
              className="flex items-start gap-2 rounded-xl border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-200"
              role="alert"
            >
              <ShieldAlert aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
              <span>{actionError}</span>
            </div>
          ) : null}

          {pendingConfirmations.length > 0 && onDecideConfirmation && task.status === "waiting_confirmation" ? (
            <div className="space-y-2 rounded-xl border border-amber-500/35 bg-amber-50/80 p-3 text-xs dark:bg-amber-950/30">
              {pendingConfirmations.map((cfm) => (
                <div className="flex flex-wrap items-center justify-between gap-2" key={cfm.confirmation_id}>
                  <div className="min-w-0">
                    <p className="font-semibold text-amber-900 dark:text-amber-200">{cfm.summary}</p>
                    <p className="font-mono text-[10.5px] text-amber-800/80 dark:text-amber-300/80">
                      目标：{cfm.target} · 票据：{cfm.confirmation_id}
                    </p>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <Button
                      disabled={pendingAction}
                      onClick={() => onDecideConfirmation(cfm.confirmation_id, true)}
                      size="xs"
                      type="button"
                    >
                      确认执行
                    </Button>
                    <Button
                      disabled={pendingAction}
                      onClick={() => onDecideConfirmation(cfm.confirmation_id, false)}
                      size="xs"
                      type="button"
                      variant="outline"
                    >
                      拒绝
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          ) : null}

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
            <div className="rounded-xl border border-border bg-muted/35 px-3 py-2 text-[11px] text-foreground/85">
              <div className="mb-1 flex items-center gap-1.5 font-medium text-foreground">
                <Sparkles aria-hidden="true" className="size-3 text-primary" />
                最新修订口径
              </div>
              <ul className="space-y-0.5 text-muted-foreground">
                {task.plan_change_notes.slice(-2).map((note, idx) => (
                  <li key={idx}>{note}</li>
                ))}
              </ul>
            </div>
          ) : null}

          {/* 协作路由原因 */}
          {task.route_reason ? (
            <p className="rounded-xl border border-border/70 bg-muted/25 px-3 py-1.5 text-[11px] text-muted-foreground">
              执行策略：{task.route_reason}
            </p>
          ) : null}

          {/* 协作成员卡片列表 */}
          {memberRuns.length > 0 ? (
            <div aria-label="协作成员状态" className="space-y-1.5">
              <p className="flex items-center gap-1.5 px-1 text-[11px] font-medium text-muted-foreground">
                <Bot aria-hidden="true" className="size-3.5 text-foreground/75" />
                参与成员（{memberRuns.length}）
              </p>
              <div className="grid gap-2 sm:grid-cols-2">
                {memberRuns.map((member) => (
                  <MemberRunCard
                    canCancel={canCancelMember}
                    key={member.member_run_id}
                    member={member}
                    onCancelMember={onCancelMember}
                    onInspectMember={onInspectMember}
                    pendingAction={pendingAction}
                  />
                ))}
              </div>
            </div>
          ) : null}

          {/* BoardUI AgentProgress 风格交错步骤列表 */}
          <ol className="flex flex-col gap-1">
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
          {task.instructions.filter((i) => i.kind === "queue" && ["running", "failed", "applied"].includes(i.status))
            .map((i) => (
              <p className="px-1 text-xs text-muted-foreground" key={i.instruction_id}>
                {i.content} · {i.answer ||
                  (i.status === "failed" ? "追问失败，请单独重试" : i.status === "running" ? "回答中" : "已回答")}
              </p>
            ))}
          {queuedItems.length > 0 ? (
            <div className="space-y-1.5 rounded-xl border border-border bg-muted/30 p-2.5">
              <p className="flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground">
                <ListPlus aria-hidden="true" className="size-3.5 text-foreground/75" />
                排队中的后续请求（不混入当前计划）
              </p>
              <ul className="space-y-1">
                {queuedItems.map((inst) => (
                  <li
                    className="flex items-center justify-between gap-2 rounded-lg border border-border/70 bg-card px-2.5 py-1.5 text-xs"
                    key={inst.instruction_id}
                  >
                    <span className="min-w-0 truncate text-foreground">{inst.content}</span>
                    {onCancelQueued ? (
                      <Button
                        aria-label={`取消排队：${inst.content}`}
                        className="size-6 shrink-0 rounded-md text-muted-foreground hover:text-destructive"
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
          {((onAmend && canAmend) || (onQueue && canQueue)) ? (
            <form className="space-y-2 border-t border-border/70 pt-2.5" onSubmit={handleSubmit}>
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1">
                  {onAmend ? (
                    <button
                      className={cn(
                        "rounded-md px-2 py-1 text-[11px] font-medium transition-colors",
                        inputMode === "amend"
                          ? "bg-foreground text-background"
                          : "text-muted-foreground hover:bg-muted hover:text-foreground",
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
                        "rounded-md px-2 py-1 text-[11px] font-medium transition-colors",
                        inputMode === "queue"
                          ? "bg-foreground text-background"
                          : "text-muted-foreground hover:bg-muted hover:text-foreground",
                      )}
                      onClick={() => setInputMode("queue")}
                      type="button"
                    >
                      排队发送下个问题
                    </button>
                  ) : null}
                </div>
                <span className="hidden text-[10.5px] text-muted-foreground sm:inline">任务执行中微调</span>
              </div>
              <div className="flex items-center gap-2">
                <input
                  aria-label={inputMode === "amend" ? "向当前任务补充要求" : "排队发送独立问题"}
                  className="h-8.5 min-w-0 flex-1 rounded-lg border border-border bg-card px-2.5 text-xs outline-none transition-colors focus:border-input focus:ring-2 focus:ring-ring/25"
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
                  className="h-8.5 rounded-lg px-3 text-xs"
                  disabled={pendingAction || !draft.trim()}
                  type="submit"
                >
                  <Send aria-hidden="true" className="size-3" />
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

function mapStepStatus(status: TaskStepRecord["status"]): AgentProgressStepStatus {
  if (status === "completed") return "completed";
  if (status === "running") return "running";
  if (status === "failed") return "failed";
  if (status === "needs_verification") return "warning";
  if (status === "invalidated") return "invalidated";
  return "pending";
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
  const mappedStatus = mapStepStatus(step.status);
  const isRunning = mappedStatus === "running";
  const isDone = mappedStatus === "completed";
  const canRetry = onRetryStep && step.status === "failed";
  const hasDetails = Boolean(
    step.deliverable
    || step.output_summary
    || step.error_message
    || step.evidence_refs.length > 0,
  );

  return (
    <li
      className={cn(
        "animate-ui-enter relative transition-all duration-200",
        isRunning
          ? hasDetails
            ? "rounded-2xl border border-border bg-card px-3 py-2 shadow-2xs dark:bg-[#2c2c2c]"
            : "rounded-full border border-border bg-card px-3 py-1.5 shadow-2xs dark:bg-[#2c2c2c]"
          : hasDetails
            ? "rounded-xl px-2 py-1.5 hover:bg-muted/30"
            : "rounded-full px-2 py-1.5 hover:bg-muted/25",
      )}
      style={{ animationDelay: `${index * 35}ms` }}
    >
      <div className="flex items-start justify-between gap-2.5">
        <div className="flex min-w-0 flex-1 items-start gap-2.5">
          <span className="mt-[2.5px] shrink-0">
            <AgentProgressStepIcon status={mappedStatus} />
          </span>
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex flex-wrap items-center gap-1.5">
              {isRunning ? (
                <span className="agent-progress-loading-text text-[13px] font-medium">
                  {step.title}
                </span>
              ) : (
                <span
                  className={cn(
                    "relative inline-block text-[13px] font-medium transition-colors duration-300",
                    isDone ? "text-muted-foreground" : step.status === "failed" ? "text-foreground" : "text-muted-foreground",
                  )}
                >
                  {step.title}
                  {isDone ? (
                    <span
                      aria-hidden="true"
                      className="agent-progress-strike absolute top-1/2 right-0 left-0 h-px origin-left bg-current"
                    />
                  ) : null}
                </span>
              )}
              {step.assigned_member ? (
                <span className="rounded-full border border-border bg-card px-1.5 py-0.2 text-[10px] text-muted-foreground">
                  {step.assigned_member}
                </span>
              ) : null}
              {step.status === "invalidated" ? (
                <span className="rounded-full bg-amber-500/12 px-1.5 py-0.2 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                  口径已变 · 待重算
                </span>
              ) : null}
              {(step.blocked_by ?? []).length > 0 ? (
                <span className="rounded-full bg-amber-500/12 px-1.5 py-0.2 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                  等待依赖：{step.blocked_by?.join(", ")}
                </span>
              ) : null}
            </div>
            {step.deliverable ? (
              <p className="text-[11px] text-muted-foreground/85">交付物：{step.deliverable}</p>
            ) : null}
            {step.output_summary ? (
              <p className="text-[11.5px] leading-relaxed text-muted-foreground">{step.output_summary}</p>
            ) : null}
            {step.error_message ? (
              <p className="text-[11.5px] leading-relaxed text-rose-600 dark:text-rose-400">{step.error_message}</p>
            ) : null}
            {step.evidence_refs.length > 0 ? (
              <div className="flex flex-wrap gap-1 pt-0.5">
                {step.evidence_refs.map((ref) => (
                  <span
                    className="rounded border border-border bg-muted/60 px-1.5 py-0.5 font-mono text-[9.5px] text-foreground/85"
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
            className="h-7 shrink-0 rounded-full px-2.5 text-[11px]"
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

function MemberRunCard({
  member,
  canCancel,
  pendingAction,
  onInspectMember,
  onCancelMember,
}: {
  member: TaskMemberSummary;
  canCancel: boolean;
  pendingAction: boolean;
  onInspectMember?: ((memberRunId: string) => void) | undefined;
  onCancelMember?: ((memberRunId: string) => void) | undefined;
}) {
  const icon =
    member.state === "completed" ? (
      <AgentProgressStepIcon status="completed" />
    ) : member.state === "running" || member.state === "pending_review" ? (
      <AgentProgressStepIcon status="running" />
    ) : member.state === "failed" ? (
      <AgentProgressStepIcon status="failed" />
    ) : member.state === "cancelled" || member.state === "cancel_requested" ? (
      <X aria-hidden="true" className="size-3.5 text-muted-foreground" />
    ) : (
      <AgentProgressStepIcon status="pending" />
    );

  const stateText: Record<string, string> = {
    assigned: "等待启动",
    running: "核对中",
    pending_review: "待验收",
    completed: "已提交依据",
    failed: "未通过",
    cancel_requested: "取消已请求",
    cancelled: "已取消",
  };

  const showCancel =
    canCancel
    && onCancelMember
    && !member.cancel_requested
    && (member.state === "assigned" || member.state === "running");

  return (
    <div className="flex flex-col justify-between gap-2 rounded-xl border border-border bg-muted/25 p-2.5">
      <div className="flex items-start gap-2">
        <span className="mt-0.5 shrink-0">{icon}</span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <strong className="truncate text-xs font-semibold text-foreground">{member.display_name}</strong>
            <span className="rounded-full border border-border bg-card px-1.5 py-0.2 text-[9.5px] text-muted-foreground">
              {stateText[member.state] ?? member.state}
            </span>
          </div>
          <p className="mt-0.5 truncate text-[11px] text-muted-foreground">
            {member.scope_summary || member.profile_id}
          </p>
          {member.latest_tool ? (
            <p className="mt-0.5 truncate font-mono text-[10px] text-muted-foreground/85">
              动作：{member.latest_tool.summary || member.latest_tool.tool_name}
            </p>
          ) : null}
          {member.error_message ? (
            <p className="mt-0.5 line-clamp-2 text-[10.5px] text-rose-600 dark:text-rose-300">
              {member.error_message}
            </p>
          ) : null}
        </div>
      </div>

      <div className="flex items-center justify-between gap-2 border-t border-border/60 pt-1.5 text-[10.5px]">
        <span className="font-mono text-muted-foreground">
          {member.tool_call_count} 次读 · {member.evidence_refs.length} 条依据
        </span>
        <div className="flex items-center gap-1">
          {showCancel ? (
            <Button
              disabled={pendingAction}
              onClick={() => onCancelMember(member.member_run_id)}
              size="xs"
              type="button"
              variant="ghost"
            >
              取消
            </Button>
          ) : null}
          {onInspectMember ? (
            <Button
              disabled={!member.member_run_id}
              onClick={() => onInspectMember(member.member_run_id)}
              size="xs"
              type="button"
              variant="outline"
            >
              <FileSearch aria-hidden="true" className="size-3" />
              {member.evidence_refs.length > 0 ? "查看依据" : "展开"}
            </Button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
