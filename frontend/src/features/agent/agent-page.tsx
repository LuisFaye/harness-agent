import { useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  Bot,
  Eye,
  FileCode2,
  Maximize2,
  Minimize2,
  PanelRightClose,
  PanelRightOpen,
  RotateCcw,
  X,
} from "lucide-react";
import { type PointerEvent as ReactPointerEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";

import { SidebarSessionPortals } from "@/components/layout/sidebar-session-slot";
import {
  EnsurePreviewSidebarProvider,
  PreviewSidebar,
  usePreviewSidebar,
} from "@/components/preview";
import { Button } from "@/components/ui/button";
import { ArtifactCard } from "@/features/artifacts/artifact-card";
import { useAuth } from "@/features/auth/auth-provider";
import { getRuntimeCapabilities } from "@/lib/api/runtime";
import type { Artifact } from "@/lib/api/schemas";
import { cn } from "@/lib/utils";

import { AgentComposer, type AgentComposerHandle } from "./agent-composer";
import { AgentSessionActions } from "./agent-session-actions";
import { ConversationWelcome } from "./conversation-welcome";
import { MemberDetailDrawer } from "./member-detail-drawer";
import { MessageScroller } from "./message-scroller";
import { createSessionId } from "./session-id";
import { SessionPanel } from "./session-panel";
import {
  readFavoriteSessionIds,
  writeFavoriteSessionIds,
} from "./session-favorites";
import { TaskPlanPanel } from "./task-plan-panel";
import { useAgentWorkspace } from "./use-agent-workspace";
import { useSessionTask } from "./use-session-task";

const RIGHT_PANEL_WIDTH_KEY = "harness-agent-right-panel-width";
const DEFAULT_RIGHT_PANEL_WIDTH = 396;
const DEFAULT_PREVIEW_PANEL_WIDTH = 540;
const MIN_RIGHT_PANEL_WIDTH = 320;
const MAX_RIGHT_PANEL_WIDTH = 820;

export function AgentPage() {
  return (
    <EnsurePreviewSidebarProvider>
      <AgentPageContent />
    </EnsurePreviewSidebarProvider>
  );
}

function AgentPageContent() {
  const { user } = useAuth();
  const userId = user!.id;
  const { sessionId: routeSessionId } = useParams();
  const navigate = useNavigate();
  const generatedSessionId = useMemo(createSessionId, []);
  const sessionId = routeSessionId || generatedSessionId;
  const composerRef = useRef<AgentComposerHandle>(null);
  const {
    activeItem: previewItem,
    closePreview,
    registerHost,
  } = usePreviewSidebar();
  const [sessionKeyword, setSessionKeyword] = useState("");
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [selectedMemberRunId, setSelectedMemberRunId] = useState<string | null>(null);
  const [rightPanelTab, setRightPanelTab] = useState<"preview" | "artifacts" | "member">("artifacts");
  const [rightPanelWidth, setRightPanelWidth] = useState<number>(() => {
    try {
      const stored = Number(window.localStorage.getItem(RIGHT_PANEL_WIDTH_KEY));
      if (Number.isFinite(stored) && stored >= MIN_RIGHT_PANEL_WIDTH && stored <= MAX_RIGHT_PANEL_WIDTH) {
        return stored;
      }
    } catch {
      // 忽略存储异常
    }
    return DEFAULT_RIGHT_PANEL_WIDTH;
  });
  const [hasManualPanelResize, setHasManualPanelResize] = useState(false);
  const [rightPanelExpanded, setRightPanelExpanded] = useState(false);
  const [isResizingPanel, setIsResizingPanel] = useState(false);

  const [favoriteSessionIds, setFavoriteSessionIds] = useState<string[]>(
    () => readFavoriteSessionIds(userId),
  );
  useEffect(() => setFavoriteSessionIds(readFavoriteSessionIds(userId)), [userId]);
  useEffect(() => registerHost(), [registerHost]);
  useEffect(() => {
    setSelectedMemberRunId(null);
    setRightPanelTab("artifacts");
    closePreview();
  }, [sessionId, closePreview]);

  // 触发任意文件/附件预览时，自动打开并切到右侧统一预览栏
  useEffect(() => {
    if (previewItem) {
      setRightPanelTab("preview");
      setInspectorOpen(true);
    }
  }, [previewItem]);

  const capabilitiesQuery = useQuery({
    queryKey: ["runtime-capabilities"],
    queryFn: getRuntimeCapabilities,
    staleTime: 60_000,
    retry: false,
  });
  const capabilities = capabilitiesQuery.data;
  const workspace = useAgentWorkspace(sessionId, sessionKeyword);
  const traceTaskId = workspace.projection?.timelineItems
    .map((item) => item.details?.task_id)
    .find((id): id is string => typeof id === "string" && id.length > 0);
  const trackedId = workspace.projection?.terminalResult?.task_id
    ?? workspace.projection?.workingState?.task_id
    ?? traceTaskId;
  const sessionTask = useSessionTask(sessionId, typeof trackedId === "string" ? trackedId : undefined);
  const tracked = sessionTask.activeTask;
  const finishedRun = workspace.projection?.terminalResult ? workspace.projection.runId : null;
  useEffect(() => {
    if (finishedRun && trackedId) void sessionTask.refresh();
  }, [sessionId, finishedRun, trackedId]);

  const bound = tracked?.attachment_ids ?? [];
  const uploaded = workspace.pendingAttachments?.flatMap((x) => x.attachment && !x.error ? [x.attachment.id] : []) ?? [];
  const replacement = uploaded.length === 1 && bound.length === 2 ? [bound[0]!, uploaded[0]!] : uploaded;
  const monthly = tracked?.steps.some((s) => s.step_id === "align_depts");
  const allowedActions = tracked?.allowed_actions;
  const canPauseTask = allowedActions
    ? allowedActions.includes("pause")
    : Boolean(monthly && tracked?.status === "running" && !tracked.can_resume);
  const canResumeTask = allowedActions
    ? allowedActions.includes("resume")
    : Boolean(monthly && tracked && (tracked.can_resume || ["paused", "queued"].includes(tracked.status)));
  const needsTaskAttention = Boolean(
    tracked && ["waiting_confirmation", "waiting_input", "paused", "failed", "needs_verification"].includes(tracked.status),
  );
  const resumeTaskDisabled = Boolean(
    workspace.isRunning
    || workspace.isUploading
    || sessionTask.pendingAction
    || (monthly ? (uploaded.length ? replacement.length !== 2 : bound.length !== 2) : false)
    || workspace.pendingAttachments.some((x) => Boolean(x.error)),
  );
  const resumeTaskLabel = monthly && uploaded.length === 1 && bound.length === 2
    ? "替换 B 期并继续"
    : uploaded.length
      ? "使用新附件继续"
      : "继续执行任务";
  const resumeTaskHint = monthly
    ? "在输入框按 A、B 顺序上传两份表格。已绑定时只上传一份会替换 B 期。"
    : "已完成分支证据已保留，将继续剩余或已变更步骤。";

  const activeSession = workspace.sessions.find((item) => item.session_id === sessionId);
  const isEmptyWelcome = !workspace.messagesLoading
    && !workspace.detailError
    && workspace.messages.length === 0
    && !workspace.projection
    && !sessionTask.activeTask;
  const sessionTitle = activeSession?.title || workspace.optimisticTitle || "新对话";

  const hasPreview = Boolean(previewItem);
  const hasMemberDetail = Boolean(selectedMemberRunId && tracked);
  const hasArtifacts = workspace.artifacts.length > 0;
  const showRightPanel = hasPreview || (!isEmptyWelcome && (hasMemberDetail || (inspectorOpen && hasArtifacts)));
  const activeRightTab: "preview" | "artifacts" | "member" =
    rightPanelTab === "preview" && hasPreview
      ? "preview"
      : rightPanelTab === "member" && hasMemberDetail
        ? "member"
        : hasArtifacts && (rightPanelTab === "artifacts" || (!hasPreview && !hasMemberDetail))
          ? "artifacts"
          : hasPreview
            ? "preview"
            : hasMemberDetail
              ? "member"
              : "artifacts";
  const basePanelWidth = activeRightTab === "preview" && !hasManualPanelResize
    ? Math.max(rightPanelWidth, DEFAULT_PREVIEW_PANEL_WIDTH)
    : rightPanelWidth;
  const effectivePanelWidth = rightPanelExpanded ? MAX_RIGHT_PANEL_WIDTH : basePanelWidth;

  function startResize(event: ReactPointerEvent<HTMLDivElement>) {
    event.preventDefault();
    const startX = event.clientX;
    const startWidth = effectivePanelWidth;
    setHasManualPanelResize(true);
    setIsResizingPanel(true);

    const onPointerMove = (moveEvent: PointerEvent) => {
      const delta = startX - moveEvent.clientX;
      const next = Math.max(MIN_RIGHT_PANEL_WIDTH, Math.min(MAX_RIGHT_PANEL_WIDTH, startWidth + delta));
      setRightPanelExpanded(false);
      setRightPanelWidth(next);
    };

    const onPointerUp = (upEvent: PointerEvent) => {
      const delta = startX - upEvent.clientX;
      const finalWidth = Math.max(MIN_RIGHT_PANEL_WIDTH, Math.min(MAX_RIGHT_PANEL_WIDTH, startWidth + delta));
      setIsResizingPanel(false);
      try {
        window.localStorage.setItem(RIGHT_PANEL_WIDTH_KEY, String(Math.round(finalWidth)));
      } catch {
        // 忽略存储异常
      }
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
    };

    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", onPointerUp);
  }

  const closeRightPanel = useCallback(() => {
    setInspectorOpen(false);
    setSelectedMemberRunId(null);
    closePreview();
  }, [closePreview]);

  const handleCompletionView = () => {
    const targetSessionId = workspace.completionNotice?.sessionId;
    if (!targetSessionId) {
      return;
    }
    workspace.markSessionRead(targetSessionId);
    selectSession(targetSessionId);
  };

  function selectSession(nextSessionId: string) {
    navigate(`/agent/${encodeURIComponent(nextSessionId)}`);
  }

  async function sendQuery(query: string) {
    if (!routeSessionId) {
      navigate(`/agent/${encodeURIComponent(sessionId)}`, { replace: true });
    }
    await workspace.sendQuery(query);
    void sessionTask.refresh();
  }

  function toggleFavoriteSession(targetSessionId: string): boolean {
    const next = favoriteSessionIds.includes(targetSessionId)
      ? favoriteSessionIds.filter((item) => item !== targetSessionId)
      : [...favoriteSessionIds, targetSessionId];
    setFavoriteSessionIds(next);
    return writeFavoriteSessionIds(userId, next);
  }

  const composerElement = (
    <AgentComposer
      variant={isEmptyWelcome ? "welcome" : "dock"}
      ref={composerRef}
      contextObservation={workspace.contextObservation}
      isRunning={workspace.isRunning}
      isUploading={workspace.isUploading}
      isStopping={workspace.isStopping}
      uploadNotice={workspace.uploadNotice}
      waitingConfirmation={workspace.projection?.status === "waiting_confirmation"}
      permissionMode={workspace.permissionMode}
      onPermissionModeChange={workspace.setPermissionMode}
      onConfirm={() => void workspace.confirmRun()}
      onCancelConfirmation={() => void workspace.cancelConfirmation()}
      onRetryAttachment={workspace.retryAttachment}
      onCancelUpload={workspace.cancelAttachmentUpload}
      onQueuedEditingChange={workspace.setQueuedEditing}
      latestRunUsage={workspace.latestRunUsage}
      queuedMessage={workspace.queuedMessage}
      onCancelQueued={workspace.cancelQueuedMessage}
      onEditQueued={workspace.editQueuedMessage}
      onRemoveAttachment={workspace.removePendingAttachment}
      onSend={sendQuery}
      onStop={workspace.stopRun}
      onUpload={workspace.uploadFiles}
      pendingAttachments={workspace.pendingAttachments}
      sessionId={sessionId}
    />
  );

  return (
    <section
      aria-labelledby="agent-page-title"
      className={cn(
        "conversation-workspace flex h-full min-h-0 flex-col",
        isResizingPanel && "select-none",
      )}
    >
      <SidebarSessionPortals
        render={() => (
          <SessionPanel
            activeSessionId={sessionId}
            className="h-full"
            completedSessionIds={workspace.completedSessionIds}
            error={workspace.sessionsError}
            favoriteSessionIds={favoriteSessionIds}
            hasMore={workspace.hasNextSessionsPage}
            keyword={sessionKeyword}
            loading={workspace.sessionsLoading}
            loadingMore={workspace.isFetchingNextSessionsPage}
            onKeywordChange={setSessionKeyword}
            onLoadMore={() => void workspace.loadNextSessionsPage()}
            onSelect={selectSession}
            onToggleFavorite={(targetId) => void toggleFavoriteSession(targetId)}
            runningSessionIds={workspace.activeSessionIds}
            sessions={workspace.sessions}
            timeFilter={workspace.timeFilter}
            totalSessions={workspace.totalSessions}
            onTimeFilterChange={workspace.setTimeFilter}
          />
        )}
      />
      {workspace.completionNotice ? (
        <CompletionToast
          notice={workspace.completionNotice}
          onClose={workspace.dismissCompletionNotice}
          onView={handleCompletionView}
        />
      ) : null}

      <div className="flex h-full min-h-0 min-w-0 flex-1 overflow-hidden">
        {/* 中间悬浮对话岛（BoardUI 无框极简 rounded-3xl chat island） */}
        <div className="workspace-stage flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-(--chat-island) lg:rounded-3xl">
          <header className="conversation-header sticky top-0 z-20 flex shrink-0 items-center justify-between gap-2.5">
            <div className="flex min-w-0 flex-1 items-center gap-2 text-xs">
              <h1 className="truncate text-[13.5px] font-medium tracking-tight text-foreground" id="agent-page-title">
                {sessionTitle}
              </h1>
              {capabilities && capabilities.status !== "collaboration_ready" ? (
                <span
                  className={cn(
                    "hidden shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium sm:inline-flex",
                    capabilities.status === "legacy_backend"
                      ? "bg-amber-500/12 text-amber-700 dark:text-amber-300"
                      : "bg-muted text-muted-foreground",
                  )}
                  title={capabilities.status_message}
                >
                  {capabilities.status === "legacy_backend" ? "服务版本需更新" : "仅单智能体"}
                </span>
              ) : null}
              {workspace.isRunning ? (
                <p
                  className="inline-flex shrink-0 items-center gap-1.5 text-[11.5px] font-medium text-muted-foreground"
                  role="status"
                >
                  <span aria-hidden="true" className="size-1.5 animate-pulse rounded-full bg-primary" />
                  {workspace.isStopping ? "正在停止…" : "运行中"}
                </p>
              ) : null}
            </div>

            <div className="flex shrink-0 items-center gap-1">
              {workspace.messages.length > 0 ? (
                <AgentSessionActions
                  isFavorite={favoriteSessionIds.includes(sessionId)}
                  messages={workspace.messages}
                  onToggleFavorite={() => toggleFavoriteSession(sessionId)}
                  sessionId={sessionId}
                  title={sessionTitle}
                />
              ) : null}
              {!isEmptyWelcome && hasArtifacts ? (
                <Button
                  aria-expanded={showRightPanel && activeRightTab === "artifacts"}
                  aria-label={showRightPanel && activeRightTab === "artifacts" ? "收起产物栏" : "展开产物栏"}
                  className={cn(
                    "inline-flex h-7.5 gap-1.5 rounded-full px-2.5 text-xs",
                    showRightPanel && activeRightTab === "artifacts" && "bg-card text-foreground shadow-2xs",
                  )}
                  onClick={() => {
                    if (showRightPanel && activeRightTab === "artifacts") {
                      closeRightPanel();
                    } else {
                      setRightPanelTab("artifacts");
                      setInspectorOpen(true);
                    }
                  }}
                  size="sm"
                  title={showRightPanel && activeRightTab === "artifacts" ? "收起产物栏" : "展开产物栏"}
                  variant="ghost"
                >
                  {showRightPanel ? <PanelRightClose aria-hidden="true" className="size-3.5" /> : <PanelRightOpen aria-hidden="true" className="size-3.5" />}
                  <span className="hidden sm:inline">产物</span>
                  <span className="font-mono text-[11px] font-medium text-muted-foreground tabular-nums">
                    {workspace.artifacts.length}
                  </span>
                </Button>
              ) : null}
            </div>
          </header>

          {isEmptyWelcome ? (
            <div className="welcome-canvas flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain">
              <ConversationWelcome
                onSelect={(text) => composerRef.current?.insertSuggestion(text)}
              >
                {composerElement}
              </ConversationWelcome>
            </div>
          ) : (
            <>
              {sessionTask.loadError ? (
                <div className="mx-auto w-full max-w-(--conversation-width) shrink-0 px-4 pt-2.5 sm:px-6">
                  <div className="flex items-center justify-between gap-2 rounded-xl border border-destructive/25 bg-destructive/6 px-3 py-2 text-xs text-destructive" role="alert">
                    <span className="flex min-w-0 items-center gap-2">
                      <AlertTriangle aria-hidden="true" className="size-3.5 shrink-0" />
                      <span className="truncate">任务加载失败 · {sessionTask.loadError}</span>
                    </span>
                    <Button onClick={() => void sessionTask.refresh()} size="xs" type="button" variant="outline">
                      <RotateCcw aria-hidden="true" className="size-3" />
                      重试
                    </Button>
                  </div>
                </div>
              ) : null}
              {sessionTask.activeTask ? (
                <div className="mx-auto w-full max-w-(--conversation-width) shrink-0 px-4 pt-2.5 sm:px-6">
                  <TaskPlanPanel
                    key={sessionTask.activeTask.task_id}
                    actionError={sessionTask.actionError}
                    canPauseTask={canPauseTask}
                    canResumeTask={canResumeTask}
                    defaultOpen={needsTaskAttention}
                    onAmend={sessionTask.amend}
                    onCancelMember={sessionTask.cancelMember}
                    onCancelQueued={sessionTask.cancelQueued}
                    onDecideConfirmation={sessionTask.decideConfirmation}
                    onInspectMember={(memberRunId) => {
                      setSelectedMemberRunId(memberRunId);
                      setRightPanelTab("member");
                      setInspectorOpen(true);
                    }}
                    onPauseTask={sessionTask.pauseTask}
                    onQueue={sessionTask.queue}
                    onResumeTask={tracked
                      ? () => void workspace.resumeTask(tracked.task_id, tracked.project_id ?? null, monthly ? replacement : uploaded)
                      : undefined}
                    onRetryStep={sessionTask.retryStep}
                    onStopTask={sessionTask.stopTask}
                    pendingAction={sessionTask.pendingAction}
                    resumeDisabled={resumeTaskDisabled}
                    resumeHint={resumeTaskHint}
                    resumeLabel={resumeTaskLabel}
                    task={sessionTask.activeTask}
                  />
                </div>
              ) : null}
              <MessageScroller
                key={sessionId}
                artifacts={workspace.artifacts}
                canRegenerate={workspace.canRegenerateLastAnswer}
                error={workspace.detailError}
                errorMessage={workspace.errorMessage}
                isRunning={workspace.isRunning}
                loading={workspace.messagesLoading}
                messages={workspace.messages}
                sessionAttachments={workspace.sessionAttachments}
                onCancelConfirmation={() => void workspace.cancelConfirmation()}
                onConfirm={() => void workspace.confirmRun()}
                onDismissError={workspace.clearError}
                onDatabaseConnect={workspace.connectDatabase}
                onRegenerate={workspace.regenerateLastAnswer}
                onSelectPrompt={(text) => composerRef.current?.insertSuggestion(text)}
                onRetry={() => void workspace.retryLastQuery()}
                projection={workspace.projection}
              />
              {composerElement}
            </>
          )}
        </div>

        {/* BoardUI 20px 可拖拽调宽分隔条（lg+ 桌面端） */}
        {showRightPanel ? (
          <div
            aria-label="调整面板大小"
            aria-orientation="vertical"
            className="group/resizer hidden w-4 shrink-0 cursor-col-resize items-center justify-center lg:flex"
            onPointerDown={startResize}
            role="separator"
            title="拖拽调整右侧面板宽度"
          >
            <span
              className={cn(
                "h-10 w-1 rounded-full bg-border transition-all duration-150 group-hover/resizer:h-16 group-hover/resizer:bg-primary/65",
                isResizingPanel && "h-20 bg-primary",
              )}
            />
          </div>
        ) : null}

        {/* BoardUI 悬浮右侧边栏（桌面端无框分栏工具条 + rounded-3xl 内容岛，移动端抽屉） */}
        {showRightPanel ? (
          <>
            <div
              aria-hidden="true"
              className="fixed inset-0 z-30 bg-black/25 backdrop-blur-xs lg:hidden"
              onClick={closeRightPanel}
            />
            <div
              className="fixed inset-y-2 right-2 z-40 flex h-[calc(100dvh-16px)] w-[min(94vw,520px)] shrink-0 flex-col overflow-hidden rounded-3xl border border-border bg-(--chat-island) shadow-2xl animate-in fade-in slide-in-from-right-4 duration-200 lg:static lg:h-full lg:w-[min(var(--right-panel-w),58vw)] lg:rounded-none lg:border-0 lg:bg-transparent lg:shadow-none"
              style={{ ["--right-panel-w" as string]: `${effectivePanelWidth}px` }}
            >
              <div className="flex h-full min-h-0 flex-col">
                {/* BoardUI 顶部柔和点睛胶囊切换条 + 极简右侧操作按钮 */}
                <div className="flex h-11 shrink-0 items-center justify-between gap-2 border-b border-border/70 px-3 lg:border-b-0 lg:px-1 lg:pb-2">
                  <div className="flex items-center gap-1" role="tablist" aria-label="右侧面板视图">
                    {hasPreview ? (
                      <button
                        aria-selected={activeRightTab === "preview"}
                        className={cn(
                          "inline-flex h-8 items-center gap-1.5 rounded-full px-3 text-xs font-medium transition-colors duration-160",
                          activeRightTab === "preview"
                            ? "bg-primary-soft font-semibold text-primary"
                            : "text-muted-foreground hover:bg-muted/75 hover:text-foreground",
                        )}
                        onClick={() => setRightPanelTab("preview")}
                        role="tab"
                        type="button"
                      >
                        <Eye aria-hidden="true" className="size-3.5" />
                        <span>预览</span>
                      </button>
                    ) : null}
                    {hasArtifacts ? (
                      <button
                        aria-selected={activeRightTab === "artifacts"}
                        className={cn(
                          "inline-flex h-8 items-center gap-1.5 rounded-full px-3 text-xs font-medium transition-colors duration-160",
                          activeRightTab === "artifacts"
                            ? "bg-primary-soft font-semibold text-primary"
                            : "text-muted-foreground hover:bg-muted/75 hover:text-foreground",
                        )}
                        onClick={() => setRightPanelTab("artifacts")}
                        role="tab"
                        type="button"
                      >
                        <FileCode2 aria-hidden="true" className="size-3.5" />
                        <span>产物</span>
                        <span className="font-mono text-[10.5px] opacity-80 tabular-nums">{workspace.artifacts.length}</span>
                      </button>
                    ) : null}
                    {hasMemberDetail ? (
                      <button
                        aria-selected={activeRightTab === "member"}
                        className={cn(
                          "inline-flex h-8 items-center gap-1.5 rounded-full px-3 text-xs font-medium transition-colors duration-160",
                          activeRightTab === "member"
                            ? "bg-primary-soft font-semibold text-primary"
                            : "text-muted-foreground hover:bg-muted/75 hover:text-foreground",
                        )}
                        onClick={() => setRightPanelTab("member")}
                        role="tab"
                        type="button"
                      >
                        <Bot aria-hidden="true" className="size-3.5" />
                        <span>成员依据</span>
                      </button>
                    ) : null}
                  </div>

                  <div className="flex items-center gap-0.5 text-muted-foreground">
                    <Button
                      aria-label={rightPanelExpanded ? "还原面板宽度" : "加宽面板"}
                      className="hidden rounded-lg hover:text-foreground lg:inline-flex"
                      onClick={() => setRightPanelExpanded((v) => !v)}
                      size="icon-xs"
                      title={rightPanelExpanded ? "还原宽度" : "加宽面板"}
                      variant="ghost"
                    >
                      {rightPanelExpanded ? <Minimize2 aria-hidden="true" className="size-3.5" /> : <Maximize2 aria-hidden="true" className="size-3.5" />}
                    </Button>
                    <Button
                      aria-label={
                        activeRightTab === "preview"
                          ? "关闭预览侧边栏"
                          : activeRightTab === "member"
                            ? "关闭成员详情"
                            : "关闭产物面板"
                      }
                      className="rounded-lg hover:text-foreground"
                      onClick={closeRightPanel}
                      size="icon-xs"
                      variant="ghost"
                    >
                      <X aria-hidden="true" className="size-3.5" />
                    </Button>
                  </div>
                </div>

                <div className="min-h-0 flex-1 overflow-hidden lg:rounded-3xl lg:bg-(--chat-island)">
                  {activeRightTab === "preview" && previewItem ? (
                    <PreviewSidebar
                      item={previewItem}
                      onClose={closeRightPanel}
                      variant="embedded"
                    />
                  ) : activeRightTab === "member" && selectedMemberRunId && tracked ? (
                    <MemberDetailDrawer
                      canCancel={Boolean(tracked.allowed_actions?.includes("cancel_member"))}
                      cancelling={sessionTask.pendingAction}
                      embedded
                      memberRunId={selectedMemberRunId}
                      onCancelMember={sessionTask.cancelMember}
                      onClose={closeRightPanel}
                      taskId={tracked.task_id}
                    />
                  ) : (
                    <aside aria-label="会话产物" className="flex h-full flex-col overflow-hidden">
                      <ul className="min-h-0 flex-1 space-y-2.5 overflow-y-auto p-3.5">
                        {workspace.artifacts.map((artifact: Artifact) => (
                          <ArtifactCard artifact={artifact} key={artifact.artifact_id} />
                        ))}
                      </ul>
                    </aside>
                  )}
                </div>
              </div>
            </div>
          </>
        ) : null}
      </div>
    </section>
  );
}

function CompletionToast({
  notice,
  onClose,
  onView,
}: {
  notice: { sessionId: string; title: string };
  onClose: () => void;
  onView: () => void;
}) {
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const frame = window.requestAnimationFrame(() => setVisible(true));
    const timer = window.setTimeout(onClose, 5000);
    return () => {
      window.cancelAnimationFrame(frame);
      window.clearTimeout(timer);
    };
  }, [notice.sessionId, onClose]);

  return (
    <div
      aria-live="polite"
      className={cn(
        "liquid-glass fixed right-5 bottom-5 z-50 max-w-[calc(100vw-2.5rem)] rounded-2xl p-3.5 transition-[opacity,transform] duration-200 motion-reduce:transition-none",
        visible ? "translate-y-0 opacity-100" : "translate-y-2 opacity-0",
      )}
      role="status"
    >
      <div className="flex items-center gap-3">
        <span aria-hidden="true" className="size-2 shrink-0 rounded-full bg-emerald-500 ring-4 ring-emerald-500/15" />
        <div className="min-w-0">
          <p className="text-[13px] font-semibold leading-tight text-foreground">任务已完成</p>
          <p className="mt-0.5 max-w-[200px] truncate text-xs text-muted-foreground">
            {notice.title || "新对话"}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <Button onClick={onView} size="sm">
            查看
          </Button>
          <Button
            aria-label="关闭通知"
            onClick={onClose}
            size="icon-sm"
            variant="ghost"
          >
            <X aria-hidden="true" className="size-3.5" />
          </Button>
        </div>
      </div>
    </div>
  );
}
