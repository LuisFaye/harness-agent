import { useQuery } from "@tanstack/react-query";
import { CheckCircle2, Coins, Cpu, Layers, ShieldAlert, ShieldCheck } from "lucide-react";

import { getGovernanceDashboard } from "@/lib/api/governance";

export function GovernanceDashboardPanel() {
  const query = useQuery({
    queryKey: ["governance-dashboard"],
    queryFn: getGovernanceDashboard,
    retry: false,
  });

  if (!query.data) {
    return null;
  }

  const data = query.data;
  const pct = `${Math.round(data.completion_rate * 100)}%`;
  const costLabel =
    typeof data.estimated_cost_usd === "number"
      ? `$${data.estimated_cost_usd.toFixed(4)}`
      : "费用未知 (unknown)";
  const failureEntries = Object.entries(data.failure_stage_breakdown);

  return (
    <section
      aria-label="质量与费用治理看板"
      className="mt-4 rounded-2xl border border-[#1d8cf8]/22 bg-gradient-to-r from-[#1d8cf8]/[0.07] via-white/80 to-sky-50/50 p-3.5 shadow-[0_10px_28px_-20px_rgba(29,140,248,0.45)] backdrop-blur-xl dark:from-[#1d8cf8]/14 dark:via-slate-900/75 dark:to-sky-950/30"
    >
      <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
        <StatPill
          icon={<CheckCircle2 className="size-4 text-emerald-600" />}
          label={`任务完成率 (${data.completed_tasks}/${data.total_tasks})`}
          value={pct}
        />
        <StatPill
          icon={<Coins className="size-4 text-[#1d8cf8]" />}
          label="累计用量 / 估算费用"
          value={`${data.total_tokens.toLocaleString()} tok · ${costLabel}`}
        />
        <StatPill
          icon={<Layers className="size-4 text-sky-600" />}
          label="默认执行模式"
          value={data.parallel_mode_default === "single_agent" ? "单 Agent 默认（受控并行待试点）" : data.parallel_mode_default}
        />
        <StatPill
          icon={
            data.isolation.shell_git_exposed ? (
              <ShieldCheck className="size-4 text-emerald-600" />
            ) : (
              <ShieldAlert className="size-4 text-amber-600" />
            )
          }
          label={`隔离边界 (${data.isolation.os_name})`}
          value={data.isolation.shell_git_exposed ? `已隔离 (${data.isolation.isolation_backend})` : "受控 Shell 已停用"}
        />
      </div>

      <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
        <span className="inline-flex items-center gap-1.5">
          <Cpu className="size-3.5 text-[#1d8cf8]" />
          视图范围：{data.scope === "all_users_admin" ? "管理员全量聚合" : "仅本人已授权记录"} · {data.isolation.reason}
        </span>
        {failureEntries.length > 0 ? (
          <div className="flex flex-wrap items-center gap-1.5">
            {failureEntries.map(([stage, count]) => (
              <span
                className="rounded-full border border-rose-400/35 bg-rose-500/10 px-2 py-0.5 font-mono text-[10px] text-rose-700 dark:text-rose-300"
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

function StatPill({
  icon,
  label,
  value,
}: {
  icon: React.ReactNode;
  label: string;
  value: string;
}) {
  return (
    <div className="flex items-center gap-2.5 rounded-xl border border-white/75 bg-white/72 px-3 py-2 backdrop-blur-md dark:border-slate-700/50 dark:bg-slate-900/65">
      <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-[#1d8cf8]/[0.08]">{icon}</span>
      <div className="min-w-0">
        <div className="truncate text-[11px] text-muted-foreground">{label}</div>
        <div className="truncate text-xs font-semibold tracking-tight">{value}</div>
      </div>
    </div>
  );
}
