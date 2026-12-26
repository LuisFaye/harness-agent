import { PageHeader } from "@/components/layout/page-header";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Brain, FlaskConical, FolderKanban, LoaderCircle, RefreshCw, Settings2, SlidersHorizontal } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  getModelConfig,
  saveModelConfig,
  testModelConnection,
  type ModelConfigWritePayload,
} from "@/lib/api/management";
import { cn } from "@/lib/utils";

import { ProjectWorkspacePanel } from "@/features/projects/project-workspace-panel";
import { MemoryManagementPanel } from "./memory-management-panel";
import { ModelConfigForm } from "./model-config-form";
import { SettingsStatusPanel } from "./settings-status-panel";

type SettingsSection = "model" | "memory" | "projects";

export function SettingsPage() {
  const queryClient = useQueryClient();
  const [activeSection, setActiveSection] = useState<SettingsSection>("model");
  const [formDirty, setFormDirty] = useState(false);
  const configQuery = useQuery({ queryKey: ["model-config"], queryFn: getModelConfig });
  const saveMutation = useMutation({
    mutationFn: saveModelConfig,
    onSuccess: async (payload) => {
      queryClient.setQueryData(["model-config"], payload);
      await queryClient.invalidateQueries({ queryKey: ["model-config"] });
    },
  });
  const testMutation = useMutation({ mutationFn: testModelConnection });

  function save(payload: ModelConfigWritePayload) {
    testMutation.reset();
    return saveMutation.mutateAsync(payload);
  }

  return (
    <section aria-labelledby="settings-title" className="mx-auto w-full max-w-6xl">
      <PageHeader title="设置" description="管理模型连接、运行参数与个人记忆作用域，让 Harness Agent 按你的方式工作。" icon={Settings2} id="settings-title">
        <div className="flex flex-wrap gap-2">
          {activeSection === "model" ? (
            <>
              <Button
                disabled={testMutation.isPending || !configQuery.data || formDirty}
                onClick={() => testMutation.mutate()}
                title={formDirty ? "请先保存当前修改后再测试连接" : "测试当前已保存的模型连接"}
                variant="outline"
              >
                {testMutation.isPending
                  ? <LoaderCircle aria-hidden="true" className="animate-spin" />
                  : <FlaskConical aria-hidden="true" />}
                {formDirty ? "保存后可测试连接" : "测试已保存连接"}
              </Button>
              <Button disabled={configQuery.isFetching} onClick={() => configQuery.refetch()} variant="outline">
                <RefreshCw aria-hidden="true" className={configQuery.isFetching ? "animate-spin" : ""} />刷新
              </Button>
            </>
          ) : (
            <Button onClick={() => queryClient.invalidateQueries({ queryKey: ["memories"] })} variant="outline">
              <RefreshCw aria-hidden="true" />刷新记忆
            </Button>
          )}
        </div>
      </PageHeader>

      {/* 液态水晶分段导航：模型连接 / 记忆管理 */}
      <div
        aria-label="设置分区"
        className="mt-5 inline-flex items-center gap-1 rounded-2xl border border-white/85 bg-white/70 p-1 shadow-xs backdrop-blur-xl dark:border-slate-700/55 dark:bg-slate-900/65"
        role="tablist"
      >
        <button
          aria-selected={activeSection === "model"}
          className={cn(
            "inline-flex items-center gap-2 rounded-xl px-4 py-2 text-xs font-medium transition-all",
            activeSection === "model"
              ? "bg-primary text-primary-foreground shadow-sm shadow-sky-500/25"
              : "text-muted-foreground hover:bg-background/70 hover:text-foreground",
          )}
          onClick={() => setActiveSection("model")}
          role="tab"
          type="button"
        >
          <SlidersHorizontal aria-hidden="true" className="size-3.5" />
          模型与连接
        </button>
        <button
          aria-selected={activeSection === "memory"}
          className={cn(
            "inline-flex items-center gap-2 rounded-xl px-4 py-2 text-xs font-medium transition-all",
            activeSection === "memory"
              ? "bg-primary text-primary-foreground shadow-sm shadow-sky-500/25"
              : "text-muted-foreground hover:bg-background/70 hover:text-foreground",
          )}
          onClick={() => setActiveSection("memory")}
          role="tab"
          type="button"
        >
          <Brain aria-hidden="true" className="size-3.5" />
          记忆管理
        </button>
        <button
          aria-selected={activeSection === "projects"}
          className={cn(
            "inline-flex items-center gap-2 rounded-xl px-4 py-2 text-xs font-medium transition-all",
            activeSection === "projects"
              ? "bg-primary text-primary-foreground shadow-sm shadow-sky-500/25"
              : "text-muted-foreground hover:bg-background/70 hover:text-foreground",
          )}
          onClick={() => setActiveSection("projects")}
          role="tab"
          type="button"
        >
          <FolderKanban aria-hidden="true" className="size-3.5" />
          项目空间
        </button>
      </div>

      {activeSection === "memory" ? (
        <MemoryManagementPanel />
      ) : activeSection === "projects" ? (
        <div className="mt-5">
          <ProjectWorkspacePanel />
        </div>
      ) : (
        <>
          {saveMutation.isSuccess ? (
            <div className="mt-5 rounded-xl border border-success/25 bg-success/5 px-4 py-3 text-sm text-success" role="status">模型配置已保存并重新读取。</div>
          ) : null}
          {saveMutation.error ? (
            <div className="mt-5 rounded-xl border border-destructive/25 bg-destructive/5 px-4 py-3 text-sm text-destructive" role="alert">{saveMutation.error.message}</div>
          ) : null}
          {testMutation.data ? (
            <div className={`mt-5 rounded-xl border px-4 py-3 text-sm ${testMutation.data.status === "ok" ? "border-success/25 bg-success/5 text-success" : "border-destructive/25 bg-destructive/5 text-destructive"}`} role="status">
              {testMutation.data.detail || testMutation.data.message || testMutation.data.error || `连接状态：${testMutation.data.status}`}
              {testMutation.data.duration_ms !== undefined ? `（${testMutation.data.duration_ms} ms）` : ""}
            </div>
          ) : null}
          {testMutation.error ? (
            <div className="mt-5 rounded-xl border border-destructive/25 bg-destructive/5 px-4 py-3 text-sm text-destructive" role="alert">{testMutation.error.message}</div>
          ) : null}

          {configQuery.isLoading ? (
            <div className="mt-6 grid min-h-72 place-items-center rounded-2xl border bg-card/80 text-sm text-muted-foreground backdrop-blur-md" role="status">
              <span className="inline-flex items-center gap-2"><LoaderCircle aria-hidden="true" className="size-4 animate-spin" />正在读取模型配置</span>
            </div>
          ) : configQuery.error ? (
            <div className="mt-6 rounded-2xl border border-destructive/25 bg-destructive/5 p-5 text-sm text-destructive" role="alert">{configQuery.error.message}</div>
          ) : configQuery.data ? (
            <div className="mt-6 grid items-start gap-5 lg:grid-cols-[minmax(0,1fr)_21rem]">
              <ModelConfigForm config={configQuery.data} onDirtyChange={setFormDirty} onSave={save} pending={saveMutation.isPending} />
              <SettingsStatusPanel config={configQuery.data} />
            </div>
          ) : (
            <div className="mt-6 grid min-h-72 place-items-center rounded-2xl border border-dashed bg-card/80 text-sm text-muted-foreground">
              <span className="inline-flex items-center gap-2"><Settings2 aria-hidden="true" />没有可展示的模型配置</span>
            </div>
          )}
        </>
      )}
    </section>
  );
}
