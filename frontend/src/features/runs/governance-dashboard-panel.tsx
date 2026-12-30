import { useQuery } from "@tanstack/react-query";
import { AlertCircle, CheckCircle2, Coins, Cpu, Layers, RefreshCw, ShieldAlert, ShieldCheck } from "lucide-react";

import { Button } from "@/components/ui/button";
import { getGovernanceDashboard } from "@/lib/api/governance";

export function GovernanceDashboardPanel() {
  const query = useQuery({
    queryKey: ["governance-dashboard"],
    queryFn: getGovernanceDashboard,
    retry: false,
  });

  if (query.isPending) {
    return (
      <section
        aria-label="质量与费用治理看板"
        className="mt-3 rounded-xl border border-border bg-muted/35 px-3.5 py-2 text-xs text-muted-foreground"
        role="status"
      >
        正在加载质量与费用治理看板...
      </section>
    );
  }

  if (query.isError) {
    const errMsg = query.error instanceof Error ? query.error.message : "无法读取治理看板数据";
    return (
      <section
        aria-label="质量与费用治理看板"
        className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-destructive/25 bg-destructive/8 px-3.5 py-2 text-xs text-destructive"
        role="alert"
      >
        <div className="flex items-center gap-2">
          <AlertCircle className="size-3.5 shrink-0" />
          <span>质量与费用治理看板加载失败：{errMsg}</span>
        </div>
        <Button
          disabled={query.isFetching}
          onClick={() => void query.refetch()}
          size="xs"
          type="button"
          variant="outline"
        >
          <RefreshCw aria-hidden="true" className={query.isFetching ? "size-3 animate-spin" : "size-3"} />
          重试
        </Button>
      </section>
    );
  }

  const data = query.data;
  if (!data) {
    return null;
  }

  const pct = data.total_tasks > 0 ? `${Math.round(data.completion_rate * 100)}%` : "暂无任务";
  const tokenLabel =
    data.tokens_status === "unknown" && data.total_tokens === 0
      ? "用量未知 (unknown)"
      : `${data.total_tokens.toLocaleString()} tok`;
  const costLabel =
    typeof data.estimated_cost_usd === "number"
      ? `$${data.estimated_cost_usd.toFixed(4)}`
      : "费用未知 (unknown)";
  const failureEntries = Object.entries(data.failure_stage_breakdown);
  const scopeLabel =
    data.scope_description ??
    (data.scope === "all_users_admin" ? "管理员全量聚合" : "仅本人已授权记录");

  return (
    <section
      aria-label="质量与费用治理看板"
      className="mt-3 overflow-hidden rounded-xl border border-border bg-muted/25"
    >
      <div className="grid divide-y divide-border sm:grid-cols-2 sm:divide-x sm:divide-y-0 lg:grid-cols-4">
        <StatCell
          icon={<CheckCircle2 className="size-3.5 text-emerald-600 dark:text-emerald-400" />}
          label={`任务完成率 (${data.completed_tasks}/${data.total_tasks})`}
          value={pct}
        />
        <StatCell
          icon={<Coins className="size-3.5 text-muted-foreground" />}
          label="累计用量 / 估算费用"
          value={`${tokenLabel} · ${costLabel}`}
        />
        <StatCell
          icon={<Layers className="size-3.5 text-muted-foreground" />}
          label="默认执行模式"
          value={data.parallel_mode_default === "single_agent" ? "单 Agent 默认（受控并行待试点）" : data.parallel_mode_default}
        />
        <StatCell
          icon={
            data.isolation.shell_git_exposed ? (
              <ShieldCheck className="size-3.5 text-emerald-600 dark:text-emerald-400" />
            ) : (
              <ShieldAlert className="size-3.5 text-amber-600 dark:text-amber-400" />
            )
          }
          label={`隔离边界 (${data.isolation.os_name})`}
          value={data.isolation.shell_git_exposed ? `已隔离 (${data.isolation.isolation_backend})` : "受控 Shell 已停用"}
        />
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border bg-muted/35 px-3 py-1.5 text-[11px] text-muted-foreground">
        <span className="inline-flex min-w-0 items-center gap-1.5 truncate">
          <Cpu className="size-3 shrink-0 text-muted-foreground" />
          <span className="truncate">视图范围：{scopeLabel}（全量历史） · {data.isolation.reason}</span>
        </span>
        {data.total_tasks === 0 ? (
          <span className="shrink-0 rounded border border-border bg-card px-1.5 py-0.2 text-[10px]">
            当前范围暂无任务记录
          </span>
        ) : null}
        {failureEntries.length > 0 ? (
          <div className="flex flex-wrap items-center gap-1.5">
            {failureEntries.map(([stage, count]) => (
              <span
                className="rounded border border-rose-400/35 bg-rose-500/10 px-1.5 py-0.2 font-mono text-[10px] text-rose-700 dark:text-rose-300"
                key={stage}
              >
                失败阶段 {stage}: {count}
              </span>
            ))}
          </div>
        ) : null}
      </div>
    </section>
  );
}

function StatCell({
  icon,
  label,
  value,
}: {
  icon: React.ReactNode;
  label: string;
  value: string;
}) {
  return (
    <div className="flex items-center gap-2.5 px-3 py-2">
      <span className="grid size-7 shrink-0 place-items-center rounded-md border border-border bg-card">{icon}</span>
      <div className="min-w-0">
        <div className="truncate text-[10.5px] text-muted-foreground">{label}</div>
        <div className="truncate text-xs font-semibold tracking-tight text-foreground tabular-nums">{value}</div>
      </div>
    </div>
  );
}
