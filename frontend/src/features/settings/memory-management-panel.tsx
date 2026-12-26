import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Brain,
  Check,
  Clock,
  Info,
  LoaderCircle,
  Pause,
  Pencil,
  Play,
  Plus,
  Search,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  createMemory,
  deleteMemory,
  listMemories,
  pauseMemory,
  resumeMemory,
  updateMemory,
  type MemoryWritePayload,
} from "@/lib/api/management";
import type { MemoryItem } from "@/lib/api/management-schemas";
import { cn } from "@/lib/utils";

const SCOPE_OPTIONS: { value: "" | "user" | "timed" | "session" | "task"; label: string }[] = [
  { value: "", label: "全部记忆" },
  { value: "user", label: "长期偏好与事实" },
  { value: "timed", label: "限时覆盖" },
  { value: "session", label: "会话约束" },
  { value: "task", label: "任务约束" },
];

const SCOPE_BADGE: Record<MemoryItem["scope"], { label: string; className: string }> = {
  user: {
    label: "长期",
    className: "border-sky-500/25 bg-sky-500/10 text-sky-700 dark:text-sky-300",
  },
  timed: {
    label: "限时覆盖",
    className: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  },
  session: {
    label: "会话级",
    className: "border-violet-500/25 bg-violet-500/10 text-violet-700 dark:text-violet-300",
  },
  task: {
    label: "任务级",
    className: "border-indigo-500/25 bg-indigo-500/10 text-indigo-700 dark:text-indigo-300",
  },
};

export function MemoryManagementPanel() {
  const queryClient = useQueryClient();
  const [scopeFilter, setScopeFilter] = useState<"" | "user" | "timed" | "session" | "task">("");
  const [keyword, setKeyword] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingValue, setEditingValue] = useState("");

  const [newKind, setNewKind] = useState<MemoryWritePayload["kind"]>("fact");
  const [newScope, setNewScope] = useState<MemoryWritePayload["scope"]>("user");
  const [newKey, setNewKey] = useState("");
  const [newText, setNewText] = useState("");
  const [newDays, setNewDays] = useState("3");

  const memoriesQuery = useQuery({
    queryKey: ["memories", scopeFilter, keyword],
    queryFn: () => listMemories({ scope: scopeFilter || undefined, q: keyword.trim() || undefined }),
  });

  const invalidate = () => queryClient.invalidateQueries({ queryKey: ["memories"] });

  const createMutation = useMutation({
    mutationFn: createMemory,
    onSuccess: async () => {
      setNewKey("");
      setNewText("");
      setCreateOpen(false);
      await invalidate();
    },
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, value, memory_text }: { id: string; value?: string; memory_text?: string }) =>
      updateMemory(id, { value, memory_text }),
    onSuccess: async () => {
      setEditingId(null);
      setEditingValue("");
      await invalidate();
    },
  });

  const togglePauseMutation = useMutation({
    mutationFn: ({ id, paused }: { id: string; paused: boolean }) =>
      paused ? resumeMemory(id) : pauseMemory(id),
    onSuccess: invalidate,
  });

  const deleteMutation = useMutation({
    mutationFn: deleteMemory,
    onSuccess: invalidate,
  });

  const items = memoriesQuery.data?.items ?? [];
  const summary = memoriesQuery.data?.summary ?? { total: 0, active: 0, paused: 0, timed: 0 };
  const notice =
    memoriesQuery.data?.notice ||
    "删除或暂停记忆仅停止后续对话注入，不会删除历史聊天原文。";

  const actionError = useMemo(
    () =>
      createMutation.error?.message ||
      updateMutation.error?.message ||
      togglePauseMutation.error?.message ||
      deleteMutation.error?.message ||
      null,
    [createMutation.error, updateMutation.error, togglePauseMutation.error, deleteMutation.error],
  );

  function handleCreateSubmit(event: React.FormEvent) {
    event.preventDefault();
    const trimmed = newText.trim();
    if (!trimmed) return;
    const days = newScope === "timed" ? Math.max(1, Number(newDays) || 3) : null;
    createMutation.mutate({
      kind: newKind,
      scope: newScope,
      key: newKind === "preference" ? (newKey.trim() || "custom_preference") : null,
      value: trimmed,
      memory_text: trimmed,
      expires_in_days: days,
    });
  }

  function startEditing(item: MemoryItem) {
    setEditingId(item.id);
    setEditingValue(item.kind === "preference" ? item.value : item.memory_text);
  }

  function submitEdit(item: MemoryItem) {
    const trimmed = editingValue.trim();
    if (!trimmed) return;
    updateMutation.mutate(
      item.kind === "preference"
        ? { id: item.id, value: trimmed }
        : { id: item.id, memory_text: trimmed, value: trimmed },
    );
  }

  return (
    <div className="mt-6 space-y-5">
      {/* 顶部 Liquid Glass 统计胶囊 */}
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <StatGlassCard icon={Brain} label="记忆总数" tone="sky" value={summary.total} />
        <StatGlassCard icon={Sparkles} label="生效中" tone="emerald" value={summary.active} />
        <StatGlassCard icon={Clock} label="限时覆盖" tone="amber" value={summary.timed} />
        <StatGlassCard icon={Pause} label="已暂停" tone="slate" value={summary.paused} />
      </div>

      {/* 说明提示条：区分删除记忆与保留历史原文 */}
      <div className="flex items-start gap-2.5 rounded-2xl border border-sky-400/25 bg-sky-50/70 px-4 py-3 text-xs leading-relaxed text-sky-900/85 shadow-xs backdrop-blur-md dark:border-sky-400/20 dark:bg-sky-950/35 dark:text-sky-100/85">
        <Info aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-primary" />
        <span>{notice}</span>
      </div>

      {/* 筛选工具栏 */}
      <div className="flex flex-col gap-3 rounded-2xl border border-white/80 bg-white/75 p-4 shadow-sm backdrop-blur-xl dark:border-slate-700/50 dark:bg-slate-900/65 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex flex-wrap items-center gap-1.5" role="tablist" aria-label="按作用域筛选记忆">
          {SCOPE_OPTIONS.map((opt) => {
            const active = scopeFilter === opt.value;
            return (
              <button
                aria-selected={active}
                className={cn(
                  "rounded-xl px-3 py-1.5 text-xs font-medium transition-all",
                  active
                    ? "bg-primary text-primary-foreground shadow-sm shadow-sky-500/25"
                    : "border border-transparent bg-muted/50 text-muted-foreground hover:border-border/70 hover:bg-background/80 hover:text-foreground",
                )}
                key={opt.value || "all"}
                onClick={() => setScopeFilter(opt.value)}
                role="tab"
                type="button"
              >
                {opt.label}
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="relative flex-1 sm:w-56 sm:flex-none">
            <Search
              aria-hidden="true"
              className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-muted-foreground"
            />
            <input
              aria-label="搜索记忆内容"
              className="h-9 w-full rounded-xl border border-border/70 bg-background/80 pr-3 pl-8 text-xs text-foreground outline-none transition-all focus:border-primary/60 focus:ring-2 focus:ring-primary/20"
              onChange={(event) => setKeyword(event.target.value)}
              placeholder="搜索偏好、事实或来源..."
              type="search"
              value={keyword}
            />
          </div>
          <Button
            className="h-9 rounded-xl px-3.5 text-xs shadow-sm shadow-sky-500/15"
            onClick={() => setCreateOpen((prev) => !prev)}
            type="button"
            variant={createOpen ? "outline" : "default"}
          >
            {createOpen ? <X aria-hidden="true" className="size-3.5" /> : <Plus aria-hidden="true" className="size-3.5" />}
            {createOpen ? "收起表单" : "新增记忆"}
          </Button>
        </div>
      </div>

      {/* 新增记忆折叠面板 */}
      {createOpen ? (
        <form
          className="space-y-3 rounded-2xl border border-primary/25 bg-white/85 p-4 shadow-md shadow-sky-500/10 backdrop-blur-xl dark:border-sky-400/25 dark:bg-slate-900/80"
          onSubmit={handleCreateSubmit}
        >
          <div className="grid gap-3 sm:grid-cols-3">
            <label className="space-y-1 text-xs">
              <span className="font-medium text-muted-foreground">类型</span>
              <select
                className="h-9 w-full rounded-xl border border-border/80 bg-background/90 px-3 text-xs"
                onChange={(event) => setNewKind(event.target.value as MemoryWritePayload["kind"])}
                value={newKind}
              >
                <option value="fact">长期事实</option>
                <option value="preference">结构化偏好</option>
                <option value="constraint">任务约束</option>
              </select>
            </label>
            <label className="space-y-1 text-xs">
              <span className="font-medium text-muted-foreground">作用范围</span>
              <select
                className="h-9 w-full rounded-xl border border-border/80 bg-background/90 px-3 text-xs"
                onChange={(event) => setNewScope(event.target.value as MemoryWritePayload["scope"])}
                value={newScope}
              >
                <option value="user">长期用户级（跨会话）</option>
                <option value="timed">限时覆盖（到期恢复默认）</option>
                <option value="session">当前会话级</option>
                <option value="task">当前任务级</option>
              </select>
            </label>
            {newScope === "timed" ? (
              <label className="space-y-1 text-xs">
                <span className="font-medium text-muted-foreground">有效天数</span>
                <input
                  className="h-9 w-full rounded-xl border border-border/80 bg-background/90 px-3 text-xs"
                  max={365}
                  min={1}
                  onChange={(event) => setNewDays(event.target.value)}
                  type="number"
                  value={newDays}
                />
              </label>
            ) : newKind === "preference" ? (
              <label className="space-y-1 text-xs">
                <span className="font-medium text-muted-foreground">偏好键名</span>
                <input
                  className="h-9 w-full rounded-xl border border-border/80 bg-background/90 px-3 text-xs"
                  onChange={(event) => setNewKey(event.target.value)}
                  placeholder="例如 response_language"
                  type="text"
                  value={newKey}
                />
              </label>
            ) : null}
          </div>

          <label className="block space-y-1 text-xs">
            <span className="font-medium text-muted-foreground">记忆内容</span>
            <textarea
              className="min-h-20 w-full rounded-xl border border-border/80 bg-background/90 px-3 py-2 text-xs leading-relaxed outline-none focus:border-primary/60 focus:ring-2 focus:ring-primary/20"
              onChange={(event) => setNewText(event.target.value)}
              placeholder="例如：月报对比默认只统计华东与华北两个大区，金额保留两位小数"
              required
              value={newText}
            />
          </label>

          <div className="flex justify-end gap-2">
            <Button onClick={() => setCreateOpen(false)} size="sm" type="button" variant="ghost">
              取消
            </Button>
            <Button disabled={createMutation.isPending || !newText.trim()} size="sm" type="submit">
              {createMutation.isPending ? <LoaderCircle aria-hidden="true" className="size-3.5 animate-spin" /> : <Check aria-hidden="true" className="size-3.5" />}
              保存记忆
            </Button>
          </div>
        </form>
      ) : null}

      {actionError ? (
        <div className="rounded-xl border border-destructive/25 bg-destructive/5 px-4 py-2.5 text-xs text-destructive" role="alert">
          {actionError}
        </div>
      ) : null}

      {/* 记忆列表 */}
      {memoriesQuery.isLoading ? (
        <div className="grid min-h-48 place-items-center rounded-2xl border border-white/75 bg-white/60 text-xs text-muted-foreground backdrop-blur-md dark:border-slate-700/50 dark:bg-slate-900/55">
          <span className="inline-flex items-center gap-2">
            <LoaderCircle aria-hidden="true" className="size-4 animate-spin text-primary" />
            正在读取记忆列表...
          </span>
        </div>
      ) : memoriesQuery.error ? (
        <div className="rounded-2xl border border-destructive/25 bg-destructive/5 p-4 text-xs text-destructive" role="alert">
          {memoriesQuery.error.message}
        </div>
      ) : items.length === 0 ? (
        <div className="grid min-h-48 place-items-center rounded-2xl border border-dashed border-border/80 bg-white/50 p-6 text-center backdrop-blur-md dark:bg-slate-900/45">
          <div className="space-y-2">
            <div className="mx-auto grid size-10 place-items-center rounded-2xl bg-sky-500/10 text-primary">
              <Brain aria-hidden="true" className="size-5" />
            </div>
            <p className="text-sm font-medium text-foreground">当前筛选下没有记忆记录</p>
            <p className="text-xs text-muted-foreground">
              对话中明确表达“以后默认…”或“记住 3 天…”会自动归档到这里，也可以点击右上角手动添加。
            </p>
          </div>
        </div>
      ) : (
        <ul className="space-y-2.5">
          {items.map((item) => {
            const scopeStyle = SCOPE_BADGE[item.scope] ?? SCOPE_BADGE.user;
            const isEditing = editingId === item.id;
            return (
              <li
                className={cn(
                  "group rounded-2xl border px-4 py-3.5 transition-all backdrop-blur-md",
                  item.paused
                    ? "border-border/60 bg-muted/35 opacity-80"
                    : "border-white/85 bg-white/80 shadow-xs hover:border-primary/35 hover:shadow-md hover:shadow-sky-500/5 dark:border-slate-700/55 dark:bg-slate-900/70",
                )}
                key={item.id}
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 flex-1 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className={cn("rounded-full border px-2 py-0.5 text-[10.5px] font-medium", scopeStyle.className)}>
                        {scopeStyle.label}
                      </span>
                      <span className="rounded-full bg-muted/70 px-2 py-0.5 text-[10.5px] text-muted-foreground">
                        {item.kind === "preference" ? `偏好${item.key ? ` · ${item.key}` : ""}` : item.kind === "constraint" ? "约束" : "事实"}
                      </span>
                      {item.paused ? (
                        <span className="rounded-full bg-slate-500/15 px-2 py-0.5 text-[10.5px] font-medium text-slate-600 dark:text-slate-300">
                          已暂停
                        </span>
                      ) : item.expired ? (
                        <span className="rounded-full bg-rose-500/15 px-2 py-0.5 text-[10.5px] font-medium text-rose-600 dark:text-rose-300">
                          已过期
                        </span>
                      ) : (
                        <span className="rounded-full bg-emerald-500/12 px-2 py-0.5 text-[10.5px] font-medium text-emerald-700 dark:text-emerald-300">
                          生效中
                        </span>
                      )}
                      {item.expires_at ? (
                        <span className="inline-flex items-center gap-1 text-[10.5px] text-amber-700 dark:text-amber-300">
                          <Clock aria-hidden="true" className="size-3" />
                          到期：{formatShortTime(item.expires_at)}
                        </span>
                      ) : null}
                    </div>

                    {isEditing ? (
                      <div className="flex flex-wrap items-center gap-2 pt-1">
                        <input
                          aria-label="编辑记忆内容"
                          className="h-8 min-w-0 flex-1 rounded-lg border border-primary/40 bg-background px-2.5 text-xs"
                          onChange={(event) => setEditingValue(event.target.value)}
                          type="text"
                          value={editingValue}
                        />
                        <Button
                          disabled={updateMutation.isPending || !editingValue.trim()}
                          onClick={() => submitEdit(item)}
                          size="xs"
                          type="button"
                        >
                          保存
                        </Button>
                        <Button onClick={() => setEditingId(null)} size="xs" type="button" variant="ghost">
                          取消
                        </Button>
                      </div>
                    ) : (
                      <p className="text-sm leading-relaxed font-medium text-foreground">
                        {item.memory_text}
                      </p>
                    )}

                    {item.source_message ? (
                      <p className="text-[11px] leading-relaxed text-muted-foreground">
                        来源消息：“{item.source_message}”
                      </p>
                    ) : null}
                  </div>

                  <div className="flex shrink-0 items-center gap-1">
                    <Button
                      aria-label={`编辑 ${item.memory_text}`}
                      className="size-8 rounded-xl text-muted-foreground hover:bg-primary-soft hover:text-primary"
                      onClick={() => startEditing(item)}
                      size="icon-xs"
                      title="编辑记忆"
                      type="button"
                      variant="ghost"
                    >
                      <Pencil aria-hidden="true" className="size-3.5" />
                    </Button>
                    <Button
                      aria-label={item.paused ? "恢复记忆" : "暂停记忆"}
                      className="size-8 rounded-xl text-muted-foreground hover:bg-amber-500/10 hover:text-amber-600"
                      disabled={togglePauseMutation.isPending}
                      onClick={() => togglePauseMutation.mutate({ id: item.id, paused: item.paused })}
                      size="icon-xs"
                      title={item.paused ? "恢复注入" : "暂停注入"}
                      type="button"
                      variant="ghost"
                    >
                      {item.paused ? <Play aria-hidden="true" className="size-3.5" /> : <Pause aria-hidden="true" className="size-3.5" />}
                    </Button>
                    <Button
                      aria-label={`删除 ${item.memory_text}`}
                      className="size-8 rounded-xl text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                      disabled={deleteMutation.isPending}
                      onClick={() => deleteMutation.mutate(item.id)}
                      size="icon-xs"
                      title="删除记忆（保留历史聊天原文）"
                      type="button"
                      variant="ghost"
                    >
                      <Trash2 aria-hidden="true" className="size-3.5" />
                    </Button>
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

function StatGlassCard({
  icon: Icon,
  label,
  value,
  tone,
}: {
  icon: typeof Brain;
  label: string;
  value: number;
  tone: "sky" | "emerald" | "amber" | "slate";
}) {
  const toneClass = {
    sky: "bg-sky-500/12 text-sky-600 dark:text-sky-300",
    emerald: "bg-emerald-500/12 text-emerald-600 dark:text-emerald-300",
    amber: "bg-amber-500/12 text-amber-600 dark:text-amber-300",
    slate: "bg-slate-500/12 text-slate-600 dark:text-slate-300",
  }[tone];

  return (
    <div className="flex items-center gap-3 rounded-2xl border border-white/80 bg-white/75 px-3.5 py-3 shadow-xs backdrop-blur-xl dark:border-slate-700/50 dark:bg-slate-900/65">
      <span className={cn("grid size-9 shrink-0 place-items-center rounded-xl", toneClass)}>
        <Icon aria-hidden="true" className="size-4" />
      </span>
      <div className="min-w-0">
        <p className="text-[11px] text-muted-foreground">{label}</p>
        <p className="text-lg font-semibold tabular-nums text-foreground">{value}</p>
      </div>
    </div>
  );
}

function formatShortTime(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}
