import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  AlertTriangle,
  Bell,
  CalendarClock,
  Check,
  CheckCircle2,
  Clock,
  FileSpreadsheet,
  Globe2,
  Pause,
  Play,
  ShieldAlert,
  Sparkles,
  Zap,
} from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  type AutomationNotification,
  type AutomationPlan,
  type PreviewScheduleResponse,
  createAutomationPlan,
  getAutomationHealth,
  listAutomationNotifications,
  listAutomations,
  markNotificationRead,
  openNotificationArtifact,
  previewAutomationSchedule,
  runAutomationNow,
  toggleAutomationStatus,
} from "@/lib/api/automations";

const PRESET_TEMPLATES = [
  { label: "每周月报对比", prompt: "每周五 18 点对比两份月报并生成差异 Excel 与三条结论" },
  { label: "工作日异常巡检", prompt: "工作日 09:30 巡检关键指标并在结果变化时通知" },
  { label: "文件上传自动核对", prompt: "上传文件完成时自动触发核对表格完整性" },
] as const;

const RULE_KIND_LABELS: Record<string, string> = {
  once: "单次执行",
  daily: "每天",
  weekdays: "工作日",
  weekly: "每周",
  monthly: "每月",
  event: "事件触发",
};

const PLAN_STATUS_META: Record<string, { label: string; badge: string }> = {
  enabled: { label: "已启用", badge: "border-emerald-400/40 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300" },
  paused: { label: "已暂停", badge: "border-amber-400/40 bg-amber-500/12 text-amber-700 dark:text-amber-300" },
  disabled: { label: "草稿/停用", badge: "border-slate-300/60 bg-slate-500/10 text-slate-600 dark:text-slate-300" },
};

export function AutomationHubPanel() {
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState<"plans" | "notifications" | "health">("plans");
  const [prompt, setPrompt] = useState("");
  const [planName, setPlanName] = useState("");
  const [timezone, setTimezone] = useState("Asia/Shanghai");
  const [notifyChangeOnly, setNotifyChangeOnly] = useState(true);
  const [requiresConfirmation, setRequiresConfirmation] = useState(false);
  const [preview, setPreview] = useState<PreviewScheduleResponse | null>(null);
  const [feedback, setFeedback] = useState<{ tone: "info" | "danger"; text: string } | null>(null);

  const plansQuery = useQuery({
    queryKey: ["automations"],
    queryFn: () => listAutomations(),
    retry: false,
  });
  const notificationsQuery = useQuery({
    queryKey: ["automation-notifications"],
    queryFn: () => listAutomationNotifications(false),
    retry: false,
  });
  const healthQuery = useQuery({
    queryKey: ["automation-health"],
    queryFn: () => getAutomationHealth(),
    enabled: activeTab === "health",
    retry: false,
  });

  const previewMutation = useMutation({
    mutationFn: () => previewAutomationSchedule(prompt.trim(), timezone),
    onSuccess: (data) => {
      setPreview(data);
      setFeedback(null);
      if (!planName.trim()) {
        setPlanName(data.prompt.slice(0, 22));
      }
    },
    onError: (err: Error) => {
      setFeedback({ tone: "danger", text: err.message });
    },
  });

  const createMutation = useMutation({
    mutationFn: async (enabled: boolean) => {
      const resolved = preview ?? (await previewAutomationSchedule(prompt.trim(), timezone));
      return createAutomationPlan({
        name: planName.trim() || resolved.prompt.slice(0, 24) || "自动计划",
        goal: resolved.goal,
        rule: resolved.rule,
        enabled,
        notify_policy: notifyChangeOnly ? "change_only" : "always",
        requires_confirmation: requiresConfirmation,
      });
    },
    onSuccess: async (created) => {
      setPrompt("");
      setPlanName("");
      setPreview(null);
      setFeedback({
        tone: "info",
        text: `已创建通用计划「${created.name}」（状态：${PLAN_STATUS_META[created.status]?.label ?? created.status}）。`,
      });
      await queryClient.invalidateQueries({ queryKey: ["automations"] });
    },
    onError: (err: Error) => {
      setFeedback({ tone: "danger", text: err.message });
    },
  });

  const toggleMutation = useMutation({
    mutationFn: ({ planId, action }: { planId: string; action: "pause" | "resume" }) =>
      toggleAutomationStatus(planId, action),
    onSuccess: async (updated) => {
      setFeedback({
        tone: "info",
        text: `计划「${updated.name}」已${updated.status === "paused" ? "暂停" : "启用"}。`,
      });
      await queryClient.invalidateQueries({ queryKey: ["automations"] });
    },
  });

  const runNowMutation = useMutation({
    mutationFn: (planId: string) => runAutomationNow(planId),
    onSuccess: async (res) => {
      setFeedback({
        tone: res.status === "completed" ? "info" : "danger",
        text:
          res.status === "completed"
            ? `手动执行完成（${res.diff_summary ?? "已产出最新结果"}），未改变原定下次触发时间。`
            : `执行结果：${res.status}${res.error_message ? ` — ${res.error_message}` : ""}`,
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["automations"] }),
        queryClient.invalidateQueries({ queryKey: ["automation-notifications"] }),
      ]);
    },
    onError: (err: Error) => setFeedback({ tone: "danger", text: err.message }),
  });

  const readMutation = useMutation({
    mutationFn: (notificationId: string) => markNotificationRead(notificationId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["automation-notifications"] });
    },
  });

  const openArtifactMutation = useMutation({
    mutationFn: ({ id, which }: { id: string; which: "current" | "previous" }) =>
      openNotificationArtifact(id, which),
    onSuccess: (res) => {
      setFeedback({
        tone: "info",
        text: `已通过实时权限校验，可打开${res.which === "current" ? "本次" : "上次"}产物：${res.artifact_id}`,
      });
    },
    onError: (err: Error) => {
      setFeedback({ tone: "danger", text: err.message });
    },
  });

  const plans = plansQuery.data?.items ?? [];
  const notifications = notificationsQuery.data?.items ?? [];
  const unreadCount = notifications.filter((n) => !n.read).length;

  return (
    <div className="space-y-5">
      {/* 液态水晶顶部导航胶囊 */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[#1d8cf8]/20 bg-gradient-to-r from-[#1d8cf8]/[0.08] via-white/75 to-sky-100/40 p-2.5 shadow-[0_10px_30px_-18px_rgba(29,140,248,0.45)] backdrop-blur-xl dark:from-[#1d8cf8]/15 dark:via-slate-900/70 dark:to-sky-950/30">
        <div className="flex flex-wrap items-center gap-1.5" role="tablist" aria-label="自动化工作区视图">
          <TabPill
            active={activeTab === "plans"}
            icon={<CalendarClock className="size-4" />}
            label={`通用自动计划 (${plans.length})`}
            onClick={() => setActiveTab("plans")}
          />
          <TabPill
            active={activeTab === "notifications"}
            badge={unreadCount > 0 ? unreadCount : undefined}
            icon={<Bell className="size-4" />}
            label="通知中心"
            onClick={() => setActiveTab("notifications")}
          />
          <TabPill
            active={activeTab === "health"}
            icon={<Activity className="size-4" />}
            label="调度排障"
            onClick={() => setActiveTab("health")}
          />
        </div>
        <span className="inline-flex items-center gap-1.5 rounded-full border border-[#1d8cf8]/25 bg-white/70 px-3 py-1 text-xs font-medium text-[#1d8cf8] backdrop-blur-md dark:bg-slate-900/70">
          <Globe2 className="size-3.5" />
          按用户时区与夏令时精准推算
        </span>
      </div>

      {feedback ? (
        <div
          className={`flex items-center gap-2 rounded-2xl border px-4 py-3 text-sm backdrop-blur-md ${
            feedback.tone === "danger"
              ? "border-destructive/30 bg-destructive/8 text-destructive"
              : "border-[#1d8cf8]/30 bg-[#1d8cf8]/10 text-sky-900 dark:text-sky-100"
          }`}
          role={feedback.tone === "danger" ? "alert" : "status"}
        >
          {feedback.tone === "danger" ? <ShieldAlert className="size-4 shrink-0" /> : <CheckCircle2 className="size-4 shrink-0 text-[#1d8cf8]" />}
          <span>{feedback.text}</span>
        </div>
      ) : null}

      {activeTab === "plans" ? (
        <div className="space-y-5">
          {/* 自然语言创建计划 · 液态水晶卡片 */}
          <section className="rounded-2xl border border-[#1d8cf8]/22 bg-white/78 p-5 shadow-[0_14px_34px_-22px_rgba(29,140,248,0.45)] backdrop-blur-xl dark:bg-slate-900/72">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span className="grid size-8 place-items-center rounded-xl bg-[#1d8cf8]/12 text-[#1d8cf8]">
                  <Sparkles className="size-4" />
                </span>
                <div>
                  <h2 className="text-sm font-semibold tracking-tight">自然语言创建通用自动计划</h2>
                  <p className="text-xs text-muted-foreground">输入周期或事件触发描述，先预览时区与最近三次触发时刻，再确认启用。</p>
                </div>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {PRESET_TEMPLATES.map((tpl) => (
                  <button
                    className="rounded-full border border-[#1d8cf8]/20 bg-[#1d8cf8]/[0.06] px-2.5 py-1 text-xs font-medium text-[#1d8cf8] transition hover:border-[#1d8cf8]/45 hover:bg-[#1d8cf8]/14"
                    key={tpl.label}
                    onClick={() => {
                      setPrompt(tpl.prompt);
                      setPlanName(tpl.label);
                      setPreview(null);
                    }}
                    type="button"
                  >
                    {tpl.label}
                  </button>
                ))}
              </div>
            </div>

            <div className="mt-4 grid gap-3 md:grid-cols-[1fr_180px]">
              <input
                aria-label="自然语言自动化需求"
                className="w-full rounded-xl border border-[#1d8cf8]/20 bg-white/85 px-3.5 py-2.5 text-sm outline-none transition focus:border-[#1d8cf8] focus:ring-2 focus:ring-[#1d8cf8]/20 dark:bg-slate-950/60"
                onChange={(e) => {
                  setPrompt(e.target.value);
                  setPreview(null);
                }}
                placeholder="例如：每周五 18 点对比两份月报并输出 Excel"
                value={prompt}
              />
              <select
                aria-label="计划时区"
                className="rounded-xl border border-[#1d8cf8]/20 bg-white/85 px-3 py-2.5 text-sm outline-none transition focus:border-[#1d8cf8] dark:bg-slate-950/60"
                onChange={(e) => {
                  setTimezone(e.target.value);
                  setPreview(null);
                }}
                value={timezone}
              >
                <option value="Asia/Shanghai">Asia/Shanghai (UTC+8)</option>
                <option value="UTC">UTC (标准时)</option>
                <option value="America/New_York">America/New_York (含夏令时)</option>
              </select>
            </div>

            <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-4 text-xs text-muted-foreground">
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input
                    checked={notifyChangeOnly}
                    className="accent-[#1d8cf8]"
                    onChange={(e) => setNotifyChangeOnly(e.target.checked)}
                    type="checkbox"
                  />
                  仅结果有变化时通知
                </label>
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input
                    checked={requiresConfirmation}
                    className="accent-[#1d8cf8]"
                    onChange={(e) => setRequiresConfirmation(e.target.checked)}
                    type="checkbox"
                  />
                  执行前挂起等待人工确认
                </label>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  disabled={!prompt.trim() || previewMutation.isPending}
                  onClick={() => previewMutation.mutate()}
                  size="sm"
                  variant="outline"
                >
                  <Clock className="size-3.5" />
                  预览触发时间
                </Button>
                <Button
                  disabled={!prompt.trim() || createMutation.isPending}
                  onClick={() => createMutation.mutate(false)}
                  size="sm"
                  variant="outline"
                >
                  存为停用草稿
                </Button>
                <Button
                  className="bg-[#1d8cf8] text-white hover:bg-[#157be0]"
                  disabled={!prompt.trim() || createMutation.isPending}
                  onClick={() => createMutation.mutate(true)}
                  size="sm"
                >
                  <Zap className="size-3.5" />
                  确认并启用
                </Button>
              </div>
            </div>

            {preview ? (
              <div className="mt-4 rounded-xl border border-[#1d8cf8]/25 bg-[#1d8cf8]/[0.05] p-3.5 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold text-sky-900 dark:text-sky-100">
                    解析结果：{RULE_KIND_LABELS[preview.rule.kind] ?? preview.rule.kind} · 时区 {preview.timezone}
                  </span>
                  <input
                    aria-label="计划名称"
                    className="rounded-lg border border-[#1d8cf8]/25 bg-white/85 px-2.5 py-1 text-xs outline-none dark:bg-slate-950/60"
                    onChange={(e) => setPlanName(e.target.value)}
                    placeholder="计划名称"
                    value={planName}
                  />
                </div>
                {preview.next_runs.length > 0 ? (
                  <ol className="mt-2.5 grid gap-1.5 sm:grid-cols-3">
                    {preview.next_runs.map((item, idx) => (
                      <li
                        className="rounded-lg border border-[#1d8cf8]/18 bg-white/75 px-2.5 py-1.5 font-mono text-[11px] text-slate-700 dark:bg-slate-900/70 dark:text-slate-200"
                        key={item.utc}
                      >
                        <span className="mr-1.5 text-[#1d8cf8]">#{idx + 1}</span>
                        {item.local.replace("T", " ").slice(0, 19)}
                      </li>
                    ))}
                  </ol>
                ) : (
                  <p className="mt-2 text-muted-foreground">事件驱动计划：将在对应已授权事件发生时按事件编号去重触发。</p>
                )}
              </div>
            ) : null}
          </section>

          {/* 计划卡片网格 */}
          {plansQuery.isLoading ? (
            <div className="rounded-2xl border border-[#1d8cf8]/15 bg-white/70 p-8 text-center text-sm text-muted-foreground backdrop-blur-md">
              正在加载通用自动化计划...
            </div>
          ) : plans.length === 0 ? (
            <div className="rounded-2xl border border-dashed border-[#1d8cf8]/25 bg-white/60 p-8 text-center backdrop-blur-md">
              <p className="text-sm font-semibold tracking-tight text-foreground">暂无自动任务</p>
              <p className="mt-1 text-xs text-muted-foreground">可在上方输入自然语言或点选模板快速创建通用自动计划。</p>
            </div>
          ) : (
            <div className="grid gap-4 lg:grid-cols-2">
              {plans.map((plan) => (
                <AutomationPlanCard
                  key={plan.plan_id}
                  onRunNow={() => runNowMutation.mutate(plan.plan_id)}
                  onToggle={() =>
                    toggleMutation.mutate({
                      planId: plan.plan_id,
                      action: plan.status === "enabled" ? "pause" : "resume",
                    })
                  }
                  plan={plan}
                  running={runNowMutation.isPending && runNowMutation.variables === plan.plan_id}
                />
              ))}
            </div>
          )}
        </div>
      ) : null}

      {activeTab === "notifications" ? (
        <section className="space-y-3" aria-label="站内通知中心">
          {notifications.length === 0 ? (
            <div className="rounded-2xl border border-dashed border-[#1d8cf8]/25 bg-white/65 p-8 text-center text-sm text-muted-foreground backdrop-blur-md">
              暂无自动化通知记录。
            </div>
          ) : (
            notifications.map((n) => (
              <NotificationRow
                key={n.notification_id}
                notification={n}
                onMarkRead={() => readMutation.mutate(n.notification_id)}
                onOpenArtifact={(which) => openArtifactMutation.mutate({ id: n.notification_id, which })}
              />
            ))
          )}
        </section>
      ) : null}

      {activeTab === "health" ? (
        <section className="rounded-2xl border border-[#1d8cf8]/20 bg-white/78 p-5 backdrop-blur-xl dark:bg-slate-900/72">
          {healthQuery.data ? (
            <div className="space-y-4">
              <div className="grid gap-3 sm:grid-cols-4">
                <MetricTile label="已启用计划" value={String(healthQuery.data.enabled_plans)} />
                <MetricTile label="待处理积压" value={String(healthQuery.data.due_backlog)} />
                <MetricTile label="调度引擎" value={healthQuery.data.scheduler_backend} mono />
                <MetricTile label="工作进程心跳" value={healthQuery.data.worker_heartbeat} mono />
              </div>
              <p className="text-xs text-muted-foreground">
                Agno Scheduler 状态：<code className="rounded bg-muted px-1.5 py-0.5">{healthQuery.data.agno_scheduler_status}</code>（无法直接采集的底层心跳如实标为 unknown）。
              </p>
            </div>
          ) : (
            <p className="text-sm text-muted-foreground">正在获取调度状态快照...</p>
          )}
        </section>
      ) : null}
    </div>
  );
}

function TabPill({
  active,
  icon,
  label,
  badge,
  onClick,
}: {
  active: boolean;
  icon: React.ReactNode;
  label: string;
  badge?: number | undefined;
  onClick: () => void;
}) {
  return (
    <button
      aria-selected={active}
      className={`inline-flex items-center gap-1.5 rounded-xl px-3.5 py-2 text-xs font-medium transition ${
        active
          ? "bg-[#1d8cf8] text-white shadow-[0_6px_18px_-8px_rgba(29,140,248,0.85)]"
          : "text-slate-600 hover:bg-[#1d8cf8]/10 hover:text-[#1d8cf8] dark:text-slate-300"
      }`}
      onClick={onClick}
      role="tab"
      type="button"
    >
      {icon}
      <span>{label}</span>
      {badge ? (
        <span className="ml-0.5 rounded-full bg-rose-500 px-1.5 py-0.2 text-[10px] font-semibold text-white">{badge}</span>
      ) : null}
    </button>
  );
}

function AutomationPlanCard({
  plan,
  running,
  onToggle,
  onRunNow,
}: {
  plan: AutomationPlan;
  running: boolean;
  onToggle: () => void;
  onRunNow: () => void;
}) {
  const statusMeta = PLAN_STATUS_META[plan.status] ?? {
    label: plan.status,
    badge: "border-border bg-muted text-muted-foreground",
  };
  return (
    <article className="rounded-2xl border border-[#1d8cf8]/18 bg-white/80 p-4 shadow-[0_12px_28px_-22px_rgba(29,140,248,0.45)] backdrop-blur-xl transition hover:border-[#1d8cf8]/40 dark:bg-slate-900/75">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="truncate text-sm font-semibold tracking-tight">{plan.name}</h3>
          <p className="mt-1 line-clamp-2 text-xs text-muted-foreground">{plan.template.goal}</p>
        </div>
        <span className={`shrink-0 rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${statusMeta.badge}`}>
          {statusMeta.label}
        </span>
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
        <span className="rounded-md bg-[#1d8cf8]/10 px-2 py-0.5 font-medium text-[#1d8cf8]">
          {RULE_KIND_LABELS[plan.rule.kind] ?? plan.rule.kind}
        </span>
        <span className="font-mono">{plan.rule.timezone}</span>
        <span>·</span>
        <span>{plan.notify_policy === "change_only" ? "变化时通知" : "每次通知"}</span>
      </div>

      {plan.next_run_at_utc ? (
        <p className="mt-2 font-mono text-[11px] text-muted-foreground">
          下次触发 (UTC)：{plan.next_run_at_utc.replace("T", " ").slice(0, 19)}
        </p>
      ) : null}
      {plan.last_result_summary ? (
        <p className="mt-2 rounded-lg border border-[#1d8cf8]/12 bg-[#1d8cf8]/[0.04] px-2.5 py-1.5 text-xs text-slate-700 dark:text-slate-200">
          最近交付：{plan.last_result_summary}
        </p>
      ) : null}
      {plan.last_error ? (
        <p className="mt-2 flex items-center gap-1.5 rounded-lg border border-destructive/25 bg-destructive/8 px-2.5 py-1.5 text-xs text-destructive">
          <AlertTriangle className="size-3.5 shrink-0" />
          {plan.last_error}
        </p>
      ) : null}

      <div className="mt-3.5 flex items-center justify-end gap-2">
        <Button onClick={onToggle} size="sm" variant="outline">
          {plan.status === "enabled" ? <Pause className="size-3.5" /> : <Play className="size-3.5" />}
          {plan.status === "enabled" ? "暂停" : "启用"}
        </Button>
        <Button
          className="border-[#1d8cf8]/30 bg-[#1d8cf8]/10 text-[#1d8cf8] hover:bg-[#1d8cf8]/20"
          disabled={running}
          onClick={onRunNow}
          size="sm"
          variant="outline"
        >
          <Zap className="size-3.5" />
          {running ? "执行中..." : "立即运行"}
        </Button>
      </div>
    </article>
  );
}

function NotificationRow({
  notification,
  onMarkRead,
  onOpenArtifact,
}: {
  notification: AutomationNotification;
  onMarkRead: () => void;
  onOpenArtifact: (which: "current" | "previous") => void;
}) {
  return (
    <article
      className={`rounded-2xl border p-4 backdrop-blur-xl transition ${
        notification.read
          ? "border-border/75 bg-white/65 dark:bg-slate-900/55"
          : "border-[#1d8cf8]/35 bg-gradient-to-r from-[#1d8cf8]/[0.08] to-white/85 shadow-[0_10px_26px_-18px_rgba(29,140,248,0.5)] dark:to-slate-900/80"
      }`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex items-center gap-2">
            {!notification.read ? <span className="size-2 rounded-full bg-[#1d8cf8]" aria-label="未读" /> : null}
            <h3 className="text-sm font-semibold">{notification.title}</h3>
            {notification.diff_summary ? (
              <span className="rounded-full border border-[#1d8cf8]/25 bg-[#1d8cf8]/10 px-2 py-0.5 text-[11px] font-medium text-[#1d8cf8]">
                {notification.diff_summary}
              </span>
            ) : null}
          </div>
          <p className="mt-1 text-xs text-muted-foreground">{notification.summary}</p>
          {notification.error_message ? (
            <p className="mt-1 text-xs text-destructive">失败原因：{notification.error_message}</p>
          ) : null}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {notification.current_artifact_id ? (
            <Button onClick={() => onOpenArtifact("current")} size="sm" variant="outline">
              <FileSpreadsheet className="size-3.5" />
              本次产物
            </Button>
          ) : null}
          {notification.previous_artifact_id ? (
            <Button onClick={() => onOpenArtifact("previous")} size="sm" variant="outline">
              上次对照
            </Button>
          ) : null}
          {!notification.read ? (
            <Button onClick={onMarkRead} size="sm" variant="ghost">
              <Check className="size-3.5" />
              标为已读
            </Button>
          ) : null}
        </div>
      </div>
    </article>
  );
}

function MetricTile({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="rounded-xl border border-[#1d8cf8]/15 bg-[#1d8cf8]/[0.04] p-3">
      <div className="text-[11px] text-muted-foreground">{label}</div>
      <div className={`mt-1 truncate text-sm font-semibold ${mono ? "font-mono" : ""}`}>{value}</div>
    </div>
  );
}
