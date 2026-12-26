import { ArrowLeftRight, Download, History, RotateCcw, ShieldAlert } from "lucide-react";

import { Button } from "@/components/ui/button";

export interface DeliverableVersionItem {
  version: number;
  filename: string;
  run_id: string;
  size_bytes: number;
  note?: string | undefined;
  rolled_back_from_version?: number | null | undefined;
  openable: string;
  content_check: string;
  layout_check: string;
  created_at: string;
}

export interface DeliverableDiffSummary {
  kind: "text" | "xlsx" | "binary";
  from_version: number;
  to_version: number;
  layout_check: string;
  unified_diff?: string[] | undefined;
  sheet_diffs?: Array<{
    sheet_name: string;
    row_delta: number;
    col_delta: number;
    total_cell_changes: number;
  }> | undefined;
  note?: string | undefined;
}

export function DeliverableVersionDrawer({
  title,
  versions,
  diff,
  onDownload,
  onRollback,
}: {
  title: string;
  versions: DeliverableVersionItem[];
  diff?: DeliverableDiffSummary | null | undefined;
  onDownload?: ((version: number) => void) | undefined;
  onRollback?: ((version: number) => void) | undefined;
}) {
  return (
    <section
      aria-label="交付物版本与差异"
      className="space-y-4 rounded-2xl border border-[#1d8cf8]/25 bg-white/82 p-4 shadow-[0_14px_34px_-22px_rgba(29,140,248,0.45)] backdrop-blur-xl dark:bg-slate-900/78"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="grid size-8 place-items-center rounded-xl bg-[#1d8cf8]/12 text-[#1d8cf8]">
            <History className="size-4" />
          </span>
          <div>
            <h3 className="text-sm font-semibold tracking-tight">{title} · 版本历史</h3>
            <p className="text-[11px] text-muted-foreground">回退将生成新版本，历史版本与对应运行始终保留可下载。</p>
          </div>
        </div>
        <span className="inline-flex items-center gap-1 rounded-full border border-amber-400/35 bg-amber-500/10 px-2.5 py-0.5 text-[11px] font-medium text-amber-700 dark:text-amber-300">
          <ShieldAlert className="size-3" />
          未检查排版
        </span>
      </div>

      <ol className="space-y-2">
        {versions.map((v) => (
          <li
            className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#1d8cf8]/15 bg-[#1d8cf8]/[0.03] px-3 py-2 text-xs"
            key={v.version}
          >
            <div>
              <div className="flex items-center gap-2 font-medium">
                <span className="rounded bg-[#1d8cf8] px-1.5 py-0.5 font-mono text-[10px] text-white">v{v.version}</span>
                <span>{v.filename}</span>
                <span className="font-mono text-[10px] text-muted-foreground">run:{v.run_id}</span>
                {v.rolled_back_from_version ? (
                  <span className="rounded bg-sky-500/12 px-1.5 py-0.5 text-[10px] text-[#1d8cf8]">
                    回退自 v{v.rolled_back_from_version}
                  </span>
                ) : null}
              </div>
              {v.note ? <p className="mt-0.5 text-[11px] text-muted-foreground">{v.note}</p> : null}
            </div>
            <div className="flex items-center gap-1.5">
              {onDownload ? (
                <Button onClick={() => onDownload(v.version)} size="sm" variant="outline">
                  <Download className="size-3" />
                  下载 v{v.version}
                </Button>
              ) : null}
              {onRollback ? (
                <Button onClick={() => onRollback(v.version)} size="sm" variant="ghost">
                  <RotateCcw className="size-3" />
                  回退到此版
                </Button>
              ) : null}
            </div>
          </li>
        ))}
      </ol>

      {diff ? (
        <div className="rounded-xl border border-[#1d8cf8]/20 bg-slate-950/[0.03] p-3 text-xs dark:bg-slate-950/60">
          <div className="flex items-center justify-between gap-2 font-semibold text-[#1d8cf8]">
            <span className="inline-flex items-center gap-1.5">
              <ArrowLeftRight className="size-3.5" />
              版本差异：v{diff.from_version} → v{diff.to_version}
            </span>
            <span className="font-mono text-[10px] text-muted-foreground">layout_check: {diff.layout_check}</span>
          </div>
          {diff.kind === "xlsx" && diff.sheet_diffs ? (
            <ul className="mt-2 space-y-1">
              {diff.sheet_diffs.map((sd) => (
                <li className="font-mono text-[11px]" key={sd.sheet_name}>
                  {sd.sheet_name}：行变化 {sd.row_delta >= 0 ? `+${sd.row_delta}` : sd.row_delta}，列变化{" "}
                  {sd.col_delta >= 0 ? `+${sd.col_delta}` : sd.col_delta}，单元格变更 {sd.total_cell_changes} 处
                </li>
              ))}
            </ul>
          ) : null}
          {diff.kind === "text" && diff.unified_diff ? (
            <pre className="mt-2 max-h-40 overflow-auto rounded-lg bg-slate-950/90 p-2.5 font-mono text-[11px] text-slate-100">
              {diff.unified_diff.join("\n")}
            </pre>
          ) : null}
          {diff.note ? <p className="mt-1.5 text-[11px] text-muted-foreground">{diff.note}</p> : null}
        </div>
      ) : null}
    </section>
  );
}
