import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BookOpen,
  Check,
  FileText,
  FolderKanban,
  Plus,
  Search,
  ShieldOff,
  Sparkles,
  X,
} from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  type KnowledgeHit,
  confirmExperienceMemory,
  createProject,
  listProjects,
  revokeProjectDocument,
  searchProjectKnowledge,
} from "@/lib/api/projects";

export function ProjectWorkspacePanel() {
  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [newName, setNewName] = useState("");
  const [newRule, setNewRule] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [hits, setHits] = useState<KnowledgeHit[] | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const projectsQuery = useQuery({
    queryKey: ["projects"],
    queryFn: () => listProjects(),
    retry: false,
  });

  const projects = projectsQuery.data?.items ?? [];
  const activeProject = projects.find((p) => p.project_id === selectedId) ?? projects[0] ?? null;

  const createMutation = useMutation({
    mutationFn: () =>
      createProject({
        name: newName.trim(),
        rules: newRule.trim() ? [newRule.trim()] : [],
      }),
    onSuccess: async (created) => {
      setNewName("");
      setNewRule("");
      setSelectedId(created.project_id);
      setNotice(`已创建隔离项目空间「${created.name}」。`);
      await queryClient.invalidateQueries({ queryKey: ["projects"] });
    },
  });

  const searchMutation = useMutation({
    mutationFn: () => searchProjectKnowledge(activeProject!.project_id, searchQuery.trim()),
    onSuccess: (res) => {
      setHits(res.items);
    },
  });

  const revokeMutation = useMutation({
    mutationFn: ({ projectId, docId }: { projectId: string; docId: string }) =>
      revokeProjectDocument(projectId, docId),
    onSuccess: async () => {
      setNotice("已撤销资料访问权限，检索将立即过滤该文档。");
      setHits(null);
      await queryClient.invalidateQueries({ queryKey: ["projects"] });
    },
  });

  const expMutation = useMutation({
    mutationFn: ({ projectId, candidateId, approved }: { projectId: string; candidateId: string; approved: boolean }) =>
      confirmExperienceMemory(projectId, candidateId, approved),
    onSuccess: async (_, vars) => {
      setNotice(vars.approved ? "经验记忆已确认并写入项目上下文。" : "已拒绝该经验记忆候选。");
      await queryClient.invalidateQueries({ queryKey: ["projects"] });
    },
  });

  return (
    <div className="space-y-5">
      {/* 创建项目液态水晶表单 */}
      <section className="rounded-2xl border border-[#1d8cf8]/22 bg-gradient-to-br from-[#1d8cf8]/[0.07] via-white/82 to-sky-50/50 p-5 shadow-[0_14px_34px_-22px_rgba(29,140,248,0.45)] backdrop-blur-xl dark:from-[#1d8cf8]/14 dark:via-slate-900/75 dark:to-slate-950/60">
        <div className="flex items-center gap-2">
          <span className="grid size-8 place-items-center rounded-xl bg-[#1d8cf8]/12 text-[#1d8cf8]">
            <FolderKanban className="size-4" />
          </span>
          <div>
            <h2 className="text-sm font-semibold tracking-tight">项目空间与规则边界</h2>
            <p className="text-xs text-muted-foreground">每个项目独立维护规则、版本化资料、工具权限与已确认经验记忆，互不串用。</p>
          </div>
        </div>

        <div className="mt-4 grid gap-2.5 sm:grid-cols-[1fr_1.4fr_auto]">
          <input
            aria-label="项目名称"
            className="rounded-xl border border-[#1d8cf8]/20 bg-white/85 px-3 py-2 text-sm outline-none focus:border-[#1d8cf8] dark:bg-slate-950/60"
            onChange={(e) => setNewName(e.target.value)}
            placeholder="项目名称（如：华东月报治理）"
            value={newName}
          />
          <input
            aria-label="项目专属规则"
            className="rounded-xl border border-[#1d8cf8]/20 bg-white/85 px-3 py-2 text-sm outline-none focus:border-[#1d8cf8] dark:bg-slate-950/60"
            onChange={(e) => setNewRule(e.target.value)}
            placeholder="专属规则（如：所有金额按万元口径汇报）"
            value={newRule}
          />
          <Button
            className="bg-[#1d8cf8] text-white hover:bg-[#157be0]"
            disabled={!newName.trim() || createMutation.isPending}
            onClick={() => createMutation.mutate()}
            size="sm"
          >
            <Plus className="size-3.5" />
            新建项目
          </Button>
        </div>
      </section>

      {notice ? (
        <div className="rounded-xl border border-[#1d8cf8]/30 bg-[#1d8cf8]/10 px-4 py-2.5 text-xs text-sky-900 dark:text-sky-100" role="status">
          {notice}
        </div>
      ) : null}

      {projects.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-[#1d8cf8]/25 bg-white/60 p-8 text-center text-sm text-muted-foreground backdrop-blur-md">
          暂无项目空间。历史会话默认保留在“未归类”，新建项目后可按需预览并迁移会话。
        </div>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[240px_1fr]">
          {/* 左侧项目列表 */}
          <aside className="space-y-1.5 rounded-2xl border border-[#1d8cf8]/18 bg-white/75 p-3 backdrop-blur-xl dark:bg-slate-900/70">
            {projects.map((p) => {
              const selected = activeProject?.project_id === p.project_id;
              return (
                <button
                  className={`flex w-full items-center justify-between rounded-xl px-3 py-2.5 text-left text-xs font-medium transition ${
                    selected
                      ? "bg-[#1d8cf8] text-white shadow-[0_6px_16px_-8px_rgba(29,140,248,0.85)]"
                      : "text-slate-700 hover:bg-[#1d8cf8]/10 dark:text-slate-200"
                  }`}
                  key={p.project_id}
                  onClick={() => {
                    setSelectedId(p.project_id);
                    setHits(null);
                  }}
                  type="button"
                >
                  <span className="truncate">{p.name}</span>
                  <span className={`rounded-full px-1.5 py-0.5 text-[10px] ${selected ? "bg-white/20 text-white" : "bg-muted text-muted-foreground"}`}>
                    {p.documents.filter((d) => d.authorized && !d.deleted).length} 资料
                  </span>
                </button>
              );
            })}
          </aside>

          {/* 右侧项目详情、版本资料检索与经验记忆审批 */}
          {activeProject ? (
            <section className="space-y-4 rounded-2xl border border-[#1d8cf8]/18 bg-white/80 p-5 backdrop-blur-xl dark:bg-slate-900/75">
              <div>
                <h3 className="text-base font-semibold tracking-tight">{activeProject.name}</h3>
                {activeProject.rules.length > 0 ? (
                  <ul className="mt-2 flex flex-wrap gap-1.5">
                    {activeProject.rules.map((r) => (
                      <li
                        className="rounded-full border border-[#1d8cf8]/25 bg-[#1d8cf8]/[0.08] px-2.5 py-0.5 text-xs text-sky-900 dark:text-sky-100"
                        key={r}
                      >
                        规则：{r}
                      </li>
                    ))}
                  </ul>
                ) : null}
              </div>

              {/* 资料关键词定位搜索 */}
              <div className="flex gap-2">
                <input
                  aria-label="检索项目资料"
                  className="flex-1 rounded-xl border border-[#1d8cf8]/20 bg-white/85 px-3 py-2 text-xs outline-none focus:border-[#1d8cf8] dark:bg-slate-950/60"
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder="按关键词检索项目资料（返回精确版本号与页码/章节位置）"
                  value={searchQuery}
                />
                <Button
                  disabled={!searchQuery.trim() || searchMutation.isPending}
                  onClick={() => searchMutation.mutate()}
                  size="sm"
                  variant="outline"
                >
                  <Search className="size-3.5" />
                  检索定位
                </Button>
              </div>

              {hits !== null ? (
                <div className="space-y-2 rounded-xl border border-[#1d8cf8]/20 bg-[#1d8cf8]/[0.04] p-3">
                  <div className="text-xs font-semibold text-[#1d8cf8]">检索命中（{hits.length} 条）</div>
                  {hits.length === 0 ? (
                    <p className="text-xs text-muted-foreground">未命中有效授权资料（已撤权或已删除文档不会返回）。</p>
                  ) : (
                    hits.map((h) => (
                      <div className="rounded-lg border border-white/60 bg-white/80 p-2.5 text-xs dark:bg-slate-900/70" key={`${h.doc_id}-${h.location}`}>
                        <div className="flex items-center justify-between gap-2 font-medium">
                          <span className="inline-flex items-center gap-1.5">
                            <BookOpen className="size-3.5 text-[#1d8cf8]" />
                            {h.title}
                          </span>
                          <span className="rounded bg-[#1d8cf8]/10 px-1.5 py-0.5 font-mono text-[10px] text-[#1d8cf8]">
                            v{h.version} · {h.location}
                          </span>
                        </div>
                        <p className="mt-1 text-muted-foreground">{h.snippet}</p>
                      </div>
                    ))
                  )}
                </div>
              ) : null}

              {/* 资料清单与即时撤权 */}
              <div>
                <h4 className="text-xs font-semibold text-muted-foreground">项目版本化资料</h4>
                <div className="mt-2 space-y-2">
                  {activeProject.documents.length === 0 ? (
                    <p className="text-xs text-muted-foreground">暂无资料。</p>
                  ) : (
                    activeProject.documents.map((doc) => (
                      <div
                        className="flex items-center justify-between gap-2 rounded-xl border border-border/75 bg-white/75 px-3 py-2 text-xs dark:bg-slate-950/50"
                        key={doc.doc_id}
                      >
                        <div className="flex min-w-0 items-center gap-2">
                          <FileText className="size-3.5 shrink-0 text-[#1d8cf8]" />
                          <span className="truncate font-medium">{doc.title}</span>
                          <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px]">v{doc.version}</span>
                          {!doc.authorized ? (
                            <span className="rounded bg-rose-500/12 px-1.5 py-0.5 text-[10px] text-rose-600">已撤权</span>
                          ) : null}
                        </div>
                        {doc.authorized && !doc.deleted ? (
                          <Button
                            onClick={() => revokeMutation.mutate({ projectId: activeProject.project_id, docId: doc.doc_id })}
                            size="sm"
                            variant="ghost"
                          >
                            <ShieldOff className="size-3.5" />
                            撤销授权
                          </Button>
                        ) : null}
                      </div>
                    ))
                  )}
                </div>
              </div>

              {/* 经验记忆待确认候选 */}
              {activeProject.experience_memories.length > 0 ? (
                <div>
                  <h4 className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground">
                    <Sparkles className="size-3.5 text-[#1d8cf8]" />
                    项目经验记忆候选
                  </h4>
                  <div className="mt-2 space-y-2">
                    {activeProject.experience_memories.map((mem) => (
                      <div
                        className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#1d8cf8]/18 bg-[#1d8cf8]/[0.04] px-3 py-2 text-xs"
                        key={mem.candidate_id}
                      >
                        <div>
                          <div className="font-medium">{mem.content}</div>
                          <div className="text-[11px] text-muted-foreground">
                            适用：{mem.applicability} · 失效：{mem.expiry_condition}
                          </div>
                        </div>
                        {mem.status === "pending_confirmation" ? (
                          <div className="flex items-center gap-1">
                            <Button
                              onClick={() =>
                                expMutation.mutate({
                                  projectId: activeProject.project_id,
                                  candidateId: mem.candidate_id,
                                  approved: true,
                                })
                              }
                              size="sm"
                              variant="outline"
                            >
                              <Check className="size-3.5 text-emerald-600" />
                              确认写入
                            </Button>
                            <Button
                              onClick={() =>
                                expMutation.mutate({
                                  projectId: activeProject.project_id,
                                  candidateId: mem.candidate_id,
                                  approved: false,
                                })
                              }
                              size="sm"
                              variant="ghost"
                            >
                              <X className="size-3.5 text-rose-500" />
                              忽略
                            </Button>
                          </div>
                        ) : (
                          <span className="rounded-full bg-emerald-500/12 px-2 py-0.5 text-[10px] font-medium text-emerald-700">
                            {mem.status === "confirmed" ? "已确认生效" : "已忽略"}
                          </span>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
            </section>
          ) : null}
        </div>
      )}
    </div>
  );
}
