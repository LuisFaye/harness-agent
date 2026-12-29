import { useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  Bot,
  CheckCircle2,
  FileSearch,
  LoaderCircle,
  Square,
  Wrench,
  X,
  XCircle,
} from "lucide-react";
import { useEffect, useRef } from "react";

import { Button } from "@/components/ui/button";
import { getTaskMemberDetail, type TaskMemberDetail } from "@/lib/api/tasks";
import { cn } from "@/lib/utils";

interface MemberDetailDrawerProps {
  taskId: string;
  memberRunId: string;
  canCancel?: boolean;
  cancelling?: boolean;
  embedded?: boolean;
  onCancelMember?: (memberRunId: string) => void;
  onClose: () => void;
}

const MEMBER_STATE_LABEL: Record<string, { label: string; className: string }> = {
  assigned: { label: "已分配", className: "border-border bg-muted text-muted-foreground" },
  running: { label: "执行中", className: "border-primary/25 bg-primary-soft text-primary" },
  pending_review: { label: "待复核", className: "border-border bg-muted text-foreground" },
  completed: { label: "已验收", className: "border-emerald-500/25 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300" },
  failed: { label: "未通过", className: "border-rose-500/25 bg-rose-500/10 text-rose-700 dark:text-rose-300" },
  cancel_requested: { label: "正在取消", className: "border-border bg-muted text-muted-foreground" },
  cancelled: { label: "已取消", className: "border-border bg-muted text-muted-foreground" },
};

export function MemberDetailDrawer({
  taskId,
  memberRunId,
  canCancel = false,
  cancelling = false,
  embedded = false,
  onCancelMember,
  onClose,
}: MemberDetailDrawerProps) {
  const closeBtnRef = useRef<HTMLButtonElement>(null);
  const triggerRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    triggerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeBtnRef.current?.focus();
    return () => {
      triggerRef.current?.focus();
    };
  }, [memberRunId]);

  const query = useQuery({
    queryKey: ["task-member-detail", taskId, memberRunId],
    queryFn: () => getTaskMemberDetail(taskId, memberRunId),
    enabled: Boolean(taskId && memberRunId),
    refetchInterval: (q) => {
      const st = q.state.data?.member.state;
      return st === "assigned" || st === "running" ? 1200 : false;
    },
    retry: false,
  });

  const detail: TaskMemberDetail | undefined = query.data?.member;
  const stateMeta = detail ? (MEMBER_STATE_LABEL[detail.state] ?? MEMBER_STATE_LABEL.running!) : null;
  const usageTokens = detail?.usage && typeof detail.usage.total_tokens === "number"
    ? `${detail.usage.total_tokens.toLocaleString()} tok`
    : "用量待返回";
  const usageCost = detail?.usage && typeof detail.usage.cost_usd === "number"
    ? `$${detail.usage.cost_usd.toFixed(4)}`
    : "费用未知";

  return (
    <>
      {!embedded ? (
        <div
          aria-hidden="true"
          className="fixed inset-0 z-30 bg-black/25 backdrop-blur-xs lg:hidden"
          onClick={onClose}
        />
      ) : null}
      <aside
        aria-label="成员执行与依据详情"
        className={cn(
          "flex h-full min-h-0 flex-col",
          embedded
            ? "w-full bg-transparent"
            : "fixed inset-y-0 right-0 z-40 w-[min(96vw,380px)] shrink-0 border-l border-border bg-card shadow-2xl animate-in fade-in slide-in-from-right-4 duration-200 lg:static lg:w-[356px] lg:shadow-none",
        )}
      >
        <div className="flex items-center justify-between gap-2 border-b border-border/70 px-4 py-3">
          <div className="flex min-w-0 items-center gap-2">
            <span className="grid size-7 shrink-0 place-items-center rounded-lg border border-border bg-card text-foreground">
              <Bot aria-hidden="true" className="size-3.5" />
            </span>
            <div className="min-w-0">
              <h2 className="truncate text-xs font-semibold text-foreground">
                {detail ? detail.display_name : "成员详情"}
              </h2>
              {detail ? (
                <p className="truncate font-mono text-[10px] text-muted-foreground">
                  {detail.profile_id} v{detail.profile_revision} · 第 {detail.attempt_no} 次尝试
                </p>
              ) : null}
            </div>
          </div>
          {!embedded ? (
            <Button
              aria-label="关闭成员详情"
              onClick={onClose}
              ref={closeBtnRef}
              size="icon-xs"
              type="button"
              variant="ghost"
            >
              <X aria-hidden="true" className="size-4" />
            </Button>
          ) : (
            <button className="sr-only" onClick={onClose} ref={closeBtnRef} type="button">
              关闭成员详情
            </button>
          )}
        </div>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-4 py-3.5 text-xs">
          {query.isPending ? (
            <div className="flex items-center gap-2 py-8 text-muted-foreground" role="status">
              <LoaderCircle aria-hidden="true" className="size-4 animate-spin" />
              正在加载成员依据与调用记录…
            </div>
          ) : query.isError ? (
            <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 p-3 text-rose-700 dark:text-rose-200" role="alert">
              无法加载该成员详情：{query.error instanceof Error ? query.error.message : "权限不足或记录不存在"}
            </div>
          ) : detail ? (
            <>
              <div className="space-y-2 rounded-xl border border-border/70 bg-background/75 p-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11px] font-medium text-muted-foreground">状态</span>
                  {stateMeta ? (
                    <span className={cn("rounded-full border px-2 py-0.5 text-[10px] font-medium", stateMeta.className)}>
                      {stateMeta.label}
                    </span>
                  ) : null}
                </div>
                <div className="flex items-start justify-between gap-2">
                  <span className="shrink-0 text-[11px] text-muted-foreground">资料范围</span>
                  <span className="text-right font-medium text-foreground">{detail.scope_summary || "受控只读范围"}</span>
                </div>
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11px] text-muted-foreground">模型 / 用量</span>
                  <span className="font-mono text-[10.5px] text-foreground">
                    {detail.model_id || "default"} · {usageTokens} · {usageCost}
                  </span>
                </div>
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11px] text-muted-foreground">运行编号</span>
                  <span className="truncate font-mono text-[10px] text-muted-foreground">{detail.member_run_id}</span>
                </div>
              </div>

              {detail.error_message ? (
                <div className="flex items-start gap-2 rounded-xl border border-rose-500/35 bg-rose-500/10 p-3 text-rose-700 dark:text-rose-200" role="alert">
                  <AlertTriangle aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
                  <span>{detail.error_message}</span>
                </div>
              ) : null}

              {/* 工具动作摘要 */}
              <section className="space-y-2">
                <h3 className="flex items-center gap-1.5 text-[11px] font-semibold text-foreground">
                  <Wrench aria-hidden="true" className="size-3.5 text-primary" />
                  只读动作（{detail.tool_calls.length} 次）
                </h3>
                {detail.tool_calls.length === 0 ? (
                  <p className="rounded-xl border border-dashed border-border/70 px-3 py-2 text-[11px] text-muted-foreground">
                    {detail.state === "running" ? "正在执行，完成后可查详细读操作" : "暂无工具调用记录"}
                  </p>
                ) : (
                  <ul className="space-y-1.5">
                    {detail.tool_calls.map((tc) => (
                      <li
                        className="rounded-xl border border-border/65 bg-background/70 px-2.5 py-2"
                        key={tc.tool_call_id}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="flex items-center gap-1.5 font-mono text-[11px] font-medium text-foreground">
                            {tc.status === "completed" ? (
                              <CheckCircle2 aria-hidden="true" className="size-3.5 text-emerald-600" />
                            ) : tc.status === "failed" ? (
                              <XCircle aria-hidden="true" className="size-3.5 text-rose-600" />
                            ) : (
                              <LoaderCircle aria-hidden="true" className="size-3.5 animate-spin text-sky-600" />
                            )}
                            {tc.tool_name}
                          </span>
                          {tc.evidence_refs.length > 0 ? (
                            <span className="rounded bg-primary-soft px-1.5 py-0.5 font-mono text-[10px] text-primary">
                              {tc.evidence_refs.join(", ")}
                            </span>
                          ) : null}
                        </div>
                        <p className="mt-1 text-[11px] text-muted-foreground">{tc.summary}</p>
                        {tc.error_message ? (
                          <p className="mt-0.5 text-[10.5px] text-rose-600 dark:text-rose-300">{tc.error_message}</p>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                )}
              </section>

              {/* 服务端签发的原文依据 */}
              <section className="space-y-2">
                <h3 className="flex items-center gap-1.5 text-[11px] font-semibold text-foreground">
                  <FileSearch aria-hidden="true" className="size-3.5 text-primary" />
                  可复查原文依据（{detail.evidences.length} 条）
                </h3>
                {detail.evidences.length === 0 ? (
                  <p className="rounded-xl border border-dashed border-border/70 px-3 py-2 text-[11px] text-muted-foreground">
                    {detail.state === "running" ? "完成后可查看原文位置" : "尚未签发原文依据"}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {detail.evidences.map((ev) => (
                      <li
                        className="rounded-xl border border-border bg-card p-2.5 shadow-2xs"
                        key={ev.evidence_id}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-mono text-[11px] font-semibold text-foreground">
                            {ev.evidence_id}
                          </span>
                          <span className="truncate text-[10.5px] text-muted-foreground">
                            {ev.filename || ev.file_id} · {ev.locator || "已定位"}
                          </span>
                        </div>
                        {ev.snippet ? (
                          <p className="mt-1.5 rounded-lg bg-muted/50 px-2 py-1.5 text-[11px] leading-relaxed text-foreground">
                            {ev.snippet}
                          </p>
                        ) : null}
                        {ev.file_version ? (
                          <p className="mt-1 font-mono text-[9.5px] text-muted-foreground">
                            文件版本：{ev.file_version}
                          </p>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                )}
              </section>

              {/* 缺失项声明 */}
              {detail.missing.length > 0 ? (
                <section className="space-y-1 rounded-xl border border-amber-500/30 bg-amber-50/70 p-2.5 dark:bg-amber-950/25">
                  <h3 className="text-[11px] font-semibold text-amber-900 dark:text-amber-200">原文未提供 / 缺失说明</h3>
                  <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-amber-800 dark:text-amber-300">
                    {detail.missing.map((item, idx) => (
                      <li key={idx}>{item}</li>
                    ))}
                  </ul>
                </section>
              ) : null}

              {canCancel && detail.can_cancel && onCancelMember ? (
                <div className="pt-2">
                  <Button
                    className="w-full"
                    disabled={cancelling}
                    onClick={() => onCancelMember(detail.member_run_id)}
                    size="sm"
                    type="button"
                    variant="outline"
                  >
                    <Square aria-hidden="true" className="size-3.5" />
                    取消该成员分支
                  </Button>
                </div>
              ) : null}
            </>
          ) : null}
        </div>
      </aside>
    </>
  );
}
