import {
  AlertTriangle,
  Bot,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  Clock,
  FileSearch,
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
import type { TaskMemberSummary, TaskRecord, TaskStepRecord } from "@/lib/api/tasks";
import { cn } from "@/lib/utils";

interface TaskPlanPanelProps {
  task: TaskRecord;
  defaultOpen?: boolean;
  pendingAction?: boolean;
  actionError?: string | null | undefined;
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
  actionError = null,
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

  const completedCount = task.verified_step_count ?? task.steps.filter((s) => s.status === "completed").length;
  const totalCount = task.required_step_count ?? task.steps.length;
  const progressPct = totalCount > 0 ? Math.round((completedCount / totalCount) * 100) : 0;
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
      className="liquid-glass rounded-2xl transition-all"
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
              {isTeamTask ? (
                <span className="rounded-full border border-indigo-400/30 bg-indigo-500/10 px-2 py-0.5 text-[10px] font-medium text-indigo-700 dark:text-indigo-300">
                  {task.execution_kind === "team_parallel"
                    ? "受控并行协作"
                    : task.team_mode === "tasks"
                      ? "动态任务协作"
                      : "多成员核对"}
                </span>
              ) : null}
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

        {onStopTask && canStop ? (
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

          {/* 协作路由原因 */}
          {task.route_reason ? (
            <p className="rounded-xl border border-border/60 bg-background/60 px-3 py-1.5 text-[11px] text-muted-foreground">
              执行策略：{task.route_reason}
            </p>
          ) : null}

          {/* 协作成员卡片列表（Phase B/C/D/E） */}
          {memberRuns.length > 0 ? (
            <div aria-label="协作成员状态" className="space-y-1.5">
              <p className="flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground">
                <Bot aria-hidden="true" className="size-3.5 text-primary" />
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
          {task.instructions.filter((i) => i.kind === "queue" && ["running", "failed", "applied"].includes(i.status))
            .map((i) => <p className="text-sm" key={i.instruction_id}>{i.content} · {i.answer ||
              (i.status === "failed" ? "追问失败，请单独重试" : i.status === "running" ? "回答中" : "已回答")}</p>)}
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
          {((onAmend && canAmend) || (onQueue && canQueue)) ? (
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

  const canRetry = onRetryStep && step.status === "failed";

  return (
    <li className="rounded-xl border border-border/55 bg-background/70 px-3 py-2.5 transition-colors hover:border-primary/25">
      <div className="flex items-start justify-between gap-2.5">
        <div className="flex min-w-0 flex-1 items-start gap-2.5">
          <span className="mt-0.5 shrink-0">{icon}</span>
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="font-mono text-[10px] text-muted-foreground">#{index + 1}</span>
              <span className="text-xs font-medium text-foreground">{step.title}</span>
              {step.assigned_member ? (
                <span className="rounded-full border border-border/70 bg-muted/40 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                  {step.assigned_member}
                </span>
              ) : null}
              {step.status === "invalidated" ? (
                <span className="rounded-full bg-amber-500/12 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                  口径已变 · 待重算
                </span>
              ) : null}
              {(step.blocked_by ?? []).length > 0 ? (
                <span className="rounded-full bg-amber-500/12 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                  等待依赖：{step.blocked_by?.join(", ")}
                </span>
              ) : null}
            </div>
            {step.deliverable ? (
              <p className="text-[10.5px] text-muted-foreground/85">交付物：{step.deliverable}</p>
            ) : null}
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
      <CheckCircle2 aria-hidden="true" className="size-4 text-emerald-600 dark:text-emerald-400" />
    ) : member.state === "running" || member.state === "pending_review" ? (
      <LoaderCircle aria-hidden="true" className="size-4 animate-spin text-primary" />
    ) : member.state === "failed" ? (
      <AlertTriangle aria-hidden="true" className="size-4 text-rose-600 dark:text-rose-400" />
    ) : member.state === "cancelled" || member.state === "cancel_requested" ? (
      <X aria-hidden="true" className="size-4 text-slate-500" />
    ) : (
      <Circle aria-hidden="true" className="size-4 text-muted-foreground/50" />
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
    <div className="flex flex-col justify-between gap-2 rounded-xl border border-border/65 bg-background/80 p-2.5">
      <div className="flex items-start gap-2">
        <span className="mt-0.5 shrink-0">{icon}</span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <strong className="truncate text-xs font-semibold text-foreground">{member.display_name}</strong>
            <span className="rounded-full border border-border/70 px-1.5 py-0.5 text-[9.5px] text-muted-foreground">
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

      <div className="flex items-center justify-between gap-2 border-t border-border/45 pt-1.5 text-[10.5px]">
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
