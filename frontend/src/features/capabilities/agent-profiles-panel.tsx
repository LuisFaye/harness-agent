import { Bot, Copy, FlaskConical, History, Power, Save, ShieldCheck } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import type { AgentProfile, AgentProfileTrialResult } from "@/lib/api/agent-profiles";
import { cn } from "@/lib/utils";

const SAFE_READONLY_TOOLS = [
  "attachment_outline",
  "attachment_read",
  "attachment_aggregate",
  "code_list",
  "code_read",
  "project_search",
  "web_search",
  "evidence_lookup",
] as const;

interface AgentProfilesPanelProps {
  items: AgentProfile[];
  canManage: boolean;
  busyProfileId?: string | null;
  trialResult?: AgentProfileTrialResult | null;
  onClone: (source: AgentProfile, name: string, allowedTools: string[]) => void;
  onUpdate: (
    profile: AgentProfile,
    patch: {
      name?: string;
      model_ref?: string;
      allowed_tools?: string[];
      enabled?: boolean;
      change_note?: string;
    },
  ) => void;
  onRollback: (profile: AgentProfile, targetRevision: number) => void;
  onTrial: (profile: AgentProfile) => void;
}

export function AgentProfilesPanel({
  items,
  canManage,
  busyProfileId = null,
  trialResult = null,
  onClone,
  onUpdate,
  onRollback,
  onTrial,
}: AgentProfilesPanelProps) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editName, setEditName] = useState("");
  const [editModel, setEditModel] = useState("");
  const [editTools, setEditTools] = useState<string[]>([]);
  const [editNote, setEditNote] = useState("");

  function startEdit(profile: AgentProfile) {
    setEditingId(profile.profile_id);
    setEditName(profile.name);
    setEditModel(profile.model_ref);
    setEditTools([...profile.allowed_tools]);
    setEditNote("");
  }

  function toggleTool(tool: string) {
    setEditTools((prev) => (prev.includes(tool) ? prev.filter((item) => item !== tool) : [...prev, tool]));
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-border/80 bg-card/75 px-4 py-3 text-xs text-muted-foreground">
        <div className="flex items-center gap-2">
          <ShieldCheck aria-hidden="true" className="size-4 text-primary" />
          <span>
            任务启动时绑定配置版本（revision），后续修改仅作用于新任务；停用或撤权立即阻断下一次工具调用。
          </span>
        </div>
        {!canManage ? (
          <span className="rounded-full border border-border px-2.5 py-0.5 text-[11px]">当前为只读摘要视图</span>
        ) : null}
      </div>

      {trialResult ? (
        <div
          className={cn(
            "rounded-2xl border px-4 py-3 text-xs",
            trialResult.status === "ready"
              ? "border-emerald-500/30 bg-emerald-500/8 text-emerald-900 dark:text-emerald-200"
              : "border-amber-500/35 bg-amber-500/10 text-amber-900 dark:text-amber-200",
          )}
          role="status"
        >
          <p className="font-semibold">
            试运行结果 · {trialResult.name || trialResult.profile_id} (v{trialResult.revision})
          </p>
          <p className="mt-1">{trialResult.summary || trialResult.reason}</p>
          <p className="mt-1 font-mono text-[11px] opacity-85">
            可见工具：{trialResult.effective_tools.join(", ") || "无"} · 外部写权限：关闭
          </p>
        </div>
      ) : null}

      <div className="grid gap-3 md:grid-cols-2">
        {items.map((profile) => {
          const isEditing = editingId === profile.profile_id;
          const busy = busyProfileId === profile.profile_id;
          const previousRevisions = (profile.history ?? []).filter((h) => h.revision < profile.revision);

          return (
            <article
              className="flex flex-col justify-between gap-3 rounded-2xl border border-border/80 bg-card p-4 shadow-2xs"
              key={profile.profile_id}
            >
              <div className="space-y-2.5">
                <div className="flex items-start justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-2.5">
                    <span className="grid size-9 shrink-0 place-items-center rounded-xl border border-primary/20 bg-primary-soft text-primary">
                      <Bot aria-hidden="true" className="size-4" />
                    </span>
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <h3 className="truncate text-sm font-semibold text-foreground">{profile.name}</h3>
                        <span className="rounded-full border border-border px-2 py-0.5 font-mono text-[10px] text-muted-foreground">
                          v{profile.revision}
                        </span>
                        <span
                          className={cn(
                            "rounded-full border px-2 py-0.5 text-[10px] font-medium",
                            profile.enabled
                              ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                              : "border-slate-400/30 bg-slate-500/10 text-slate-500",
                          )}
                        >
                          {profile.enabled ? "已启用" : "已停用"}
                        </span>
                      </div>
                      <p className="font-mono text-[11px] text-muted-foreground">
                        {profile.profile_id} · role={profile.role} · model={profile.model_ref}
                      </p>
                    </div>
                  </div>
                </div>

                <p className="text-xs leading-relaxed text-muted-foreground">{profile.description}</p>

                {!isEditing ? (
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap gap-1.5">
                      {profile.allowed_tools.length > 0 ? (
                        profile.allowed_tools.map((t) => (
                          <span
                            className="rounded-lg border border-sky-400/25 bg-sky-500/8 px-2 py-0.5 font-mono text-[10.5px] text-primary"
                            key={t}
                          >
                            {t}
                          </span>
                        ))
                      ) : (
                        <span className="text-[11px] text-muted-foreground">仅持有框架协调工具（无直接业务读工具）</span>
                      )}
                    </div>
                    <p className="font-mono text-[10.5px] text-muted-foreground">
                      上限：{profile.limits.max_tool_calls} 次调用 / {profile.limits.max_turns} 轮 / {profile.limits.max_duration_seconds}s · 契约 {profile.output_contract}
                    </p>
                  </div>
                ) : (
                  <div className="space-y-2.5 rounded-xl border border-border/75 bg-muted/25 p-3 text-xs">
                    <label className="grid gap-1">
                      <span className="text-[11px] font-medium text-muted-foreground">角色名称</span>
                      <input
                        className="h-8 rounded-lg border border-border bg-background px-2.5 text-xs"
                        onChange={(e) => setEditName(e.target.value)}
                        type="text"
                        value={editName}
                      />
                    </label>
                    <label className="grid gap-1">
                      <span className="text-[11px] font-medium text-muted-foreground">已登记模型引用（不含密钥）</span>
                      <input
                        className="h-8 rounded-lg border border-border bg-background px-2.5 font-mono text-xs"
                        onChange={(e) => setEditModel(e.target.value)}
                        type="text"
                        value={editModel}
                      />
                    </label>
                    <div className="space-y-1">
                      <span className="text-[11px] font-medium text-muted-foreground">允许的只读工具白名单</span>
                      <div className="flex flex-wrap gap-1.5">
                        {SAFE_READONLY_TOOLS.map((tool) => {
                          const checked = editTools.includes(tool);
                          return (
                            <button
                              className={cn(
                                "rounded-lg border px-2 py-1 font-mono text-[10.5px] transition-colors",
                                checked
                                  ? "border-primary/40 bg-primary-soft text-primary"
                                  : "border-border bg-background text-muted-foreground",
                              )}
                              key={tool}
                              onClick={() => toggleTool(tool)}
                              type="button"
                            >
                              {checked ? "✓ " : ""}{tool}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                    <label className="grid gap-1">
                      <span className="text-[11px] font-medium text-muted-foreground">变更说明</span>
                      <input
                        className="h-8 rounded-lg border border-border bg-background px-2.5 text-xs"
                        onChange={(e) => setEditNote(e.target.value)}
                        placeholder="例如：去掉表格聚合工具，仅保留 PDF 定位"
                        type="text"
                        value={editNote}
                      />
                    </label>
                    <div className="flex items-center gap-2 pt-1">
                      <Button
                        disabled={busy}
                        onClick={() => {
                          onUpdate(profile, {
                            name: editName,
                            model_ref: editModel,
                            allowed_tools: editTools,
                            change_note: editNote,
                          });
                          setEditingId(null);
                        }}
                        size="xs"
                        type="button"
                      >
                        <Save aria-hidden="true" className="size-3" />
                        保存为 v{profile.revision + 1}
                      </Button>
                      <Button onClick={() => setEditingId(null)} size="xs" type="button" variant="ghost">
                        取消
                      </Button>
                    </div>
                  </div>
                )}
              </div>

              {canManage ? (
                <div className="flex flex-wrap items-center gap-1.5 border-t border-border/60 pt-2.5">
                  {!isEditing ? (
                    <Button disabled={busy} onClick={() => startEdit(profile)} size="xs" type="button" variant="outline">
                      配置工具与模型
                    </Button>
                  ) : null}
                  <Button
                    disabled={busy}
                    onClick={() =>
                      onClone(
                        profile,
                        `${profile.name} 副本`,
                        profile.allowed_tools.filter((t) => t !== "attachment_aggregate"),
                      )
                    }
                    size="xs"
                    type="button"
                    variant="outline"
                  >
                    <Copy aria-hidden="true" className="size-3" />
                    复制模板
                  </Button>
                  <Button disabled={busy} onClick={() => onTrial(profile)} size="xs" type="button" variant="outline">
                    <FlaskConical aria-hidden="true" className="size-3" />
                    试运行
                  </Button>
                  <Button
                    disabled={busy}
                    onClick={() =>
                      onUpdate(profile, {
                        enabled: !profile.enabled,
                        change_note: profile.enabled ? "管理员停用角色" : "管理员启用角色",
                      })
                    }
                    size="xs"
                    type="button"
                    variant="ghost"
                  >
                    <Power aria-hidden="true" className="size-3" />
                    {profile.enabled ? "停用" : "启用"}
                  </Button>
                  {previousRevisions.length > 0 ? (
                    <Button
                      disabled={busy}
                      onClick={() => onRollback(profile, previousRevisions[previousRevisions.length - 1]!.revision)}
                      size="xs"
                      type="button"
                      variant="ghost"
                    >
                      <History aria-hidden="true" className="size-3" />
                      回滚至 v{previousRevisions[previousRevisions.length - 1]!.revision}
                    </Button>
                  ) : null}
                </div>
              ) : null}
            </article>
          );
        })}
      </div>
    </div>
  );
}
