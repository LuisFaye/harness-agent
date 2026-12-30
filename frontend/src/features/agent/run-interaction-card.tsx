import {
  AlertTriangle,
  CircleStop,
  HelpCircle,
  RotateCcw,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import type { DatabaseConnectionWritePayload } from "@/lib/api/management";
import type { RunProjection } from "@/lib/stream/run-projection";
import { DatabaseConnectionForm } from "@/features/capabilities/database-connection-form";

interface RunInteractionCardProps {
  projection: RunProjection | null;
  errorMessage: string | null;
  busy: boolean;
  onConfirm: () => void;
  onCancel: () => void;
  onRetry: () => void;
  onDismissError: () => void;
  onDatabaseConnect?: (payload: DatabaseConnectionWritePayload, requestId: string) => Promise<void>;
}

export function RunInteractionCard({
  projection,
  errorMessage,
  busy,
  onConfirm,
  onCancel,
  onRetry,
  onDismissError,
  onDatabaseConnect,
}: RunInteractionCardProps) {
  if (projection?.status === "waiting_confirmation") {
    const actionHint = projection.workingState?.current_action
      || projection.workingState?.blocker
      || (projection.missingInfo.length ? projection.missingInfo.join("；") : "");
    return (
      <section
        aria-label="高风险操作确认"
        className="my-2.5 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/30 bg-amber-500/[0.06] px-3.5 py-2.5"
        role="group"
      >
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="size-2 shrink-0 rounded-full bg-amber-500 animate-pulse" />
            <h2 className="text-xs font-semibold text-foreground">等待确认执行操作</h2>
          </div>
          {actionHint ? (
            <p className="mt-1 pl-4 text-xs text-muted-foreground">{actionHint}</p>
          ) : null}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <Button
            className="h-7 rounded-lg bg-amber-600 px-3 text-xs font-medium text-white shadow-2xs hover:bg-amber-700"
            disabled={busy}
            onClick={onConfirm}
            size="sm"
          >
            确认执行
          </Button>
          <Button
            className="h-7 rounded-lg px-2.5 text-xs text-muted-foreground hover:text-foreground"
            disabled={busy}
            onClick={onCancel}
            size="sm"
            variant="ghost"
          >
            取消
          </Button>
        </div>
      </section>
    );
  }

  if (projection?.status === "waiting_input") {
    if (projection.interaction?.type === "database_connection") {
      const interaction = projection.interaction;
      return (
        <section className="my-2.5 rounded-xl border border-border/70 bg-card/80 p-3 sm:p-4 shadow-2xs" aria-labelledby={`database-connection-${interaction.request_id}`}>
          <div className="mb-3 flex items-start gap-2.5">
            <div className="grid size-7 shrink-0 place-items-center rounded-lg bg-primary-soft text-primary">
              <HelpCircle aria-hidden="true" className="size-4" />
            </div>
            <div>
              <h2 className="text-xs font-semibold text-foreground" id={`database-connection-${interaction.request_id}`}>{interaction.title}</h2>
              <p className="mt-0.5 text-xs text-muted-foreground">{interaction.description}</p>
              <p className="mt-0.5 text-[10.5px] text-muted-foreground/75">保存范围：当前 Agent 的所有后续会话</p>
            </div>
          </div>
          <DatabaseConnectionForm
            initial={interaction}
            onSubmit={async (payload) => {
              if (!onDatabaseConnect) {
                throw new Error("当前页面没有启用数据库连接提交能力。");
              }
              await onDatabaseConnect(payload, interaction.request_id);
            }}
          />
        </section>
      );
    }
    return (
      <div className="my-2 flex items-center gap-2 py-1 text-xs text-muted-foreground">
        <span className="size-1.5 rounded-full bg-primary" />
        <span>
          {projection.missingInfo.length
            ? `请补充：${projection.missingInfo.join("；")}`
            : "请在输入框补充所需信息后继续。"}
        </span>
      </div>
    );
  }

  if (errorMessage || projection?.status === "failed") {
    return (
      <div
        className="my-2.5 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-destructive/25 bg-destructive/[0.06] px-3.5 py-2 text-xs text-destructive"
        role="alert"
      >
        <div className="flex items-center gap-2 min-w-0 flex-1">
          <AlertTriangle aria-hidden="true" className="size-3.5 shrink-0" />
          <span className="truncate">
            运行未完成：{failedRunMessage(errorMessage, projection)}
          </span>
        </div>
        <div className="flex items-center gap-1 shrink-0">
          <Button className="h-6.5 rounded px-2 text-xs" disabled={busy} onClick={onRetry} size="sm" variant="outline">
            <RotateCcw aria-hidden="true" className="size-3 mr-1" />
            重试
          </Button>
          <Button className="h-6.5 rounded px-1.5 text-xs" onClick={onDismissError} size="sm" variant="ghost">关闭</Button>
        </div>
      </div>
    );
  }

  if (projection?.status === "cancel_requested" || projection?.status === "cancelled") {
    return (
      <p className="my-1.5 flex items-center gap-2 py-1 text-xs text-muted-foreground" role="status">
        <CircleStop aria-hidden="true" className="size-3.5 text-muted-foreground/80" />
        <span>{projection.status === "cancelled" ? "任务已取消。" : "停止请求已提交，正在等待安全结束。"}</span>
      </p>
    );
  }

  return null;
}

function failedRunMessage(errorMessage: string | null, projection: RunProjection | null): string {
  const terminal = projection?.terminalResult;
  const terminalMessage = [terminal?.error_message, terminal?.stop_reason]
    .find((value) => typeof value === "string" && value.trim());
  return errorMessage
    || projection?.error?.message
    || (typeof terminalMessage === "string" ? terminalMessage.trim() : "")
    || "请稍后重试。";
}
