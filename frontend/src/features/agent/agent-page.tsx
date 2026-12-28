import { useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  MessageSquareText,
  PanelRightClose,
  PanelRightOpen,
  RotateCcw,
  X,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";

import { SidebarSessionPortals } from "@/components/layout/sidebar-session-slot";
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

export function AgentPage() {
  const { user } = useAuth();
  const userId = user!.id;
  const { sessionId: routeSessionId } = useParams();
  const navigate = useNavigate();
  const generatedSessionId = useMemo(createSessionId, []);
  const sessionId = routeSessionId || generatedSessionId;
  const composerRef = useRef<AgentComposerHandle>(null);
  const [sessionKeyword, setSessionKeyword] = useState("");
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [selectedMemberRunId, setSelectedMemberRunId] = useState<string | null>(null);
  const [favoriteSessionIds, setFavoriteSessionIds] = useState<string[]>(
    () => readFavoriteSessionIds(userId),
  );
  useEffect(() => setFavoriteSessionIds(readFavoriteSessionIds(userId)), [userId]);
  useEffect(() => setSelectedMemberRunId(null), [sessionId]);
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
  const showInspector = inspectorOpen && !isEmptyWelcome && !selectedMemberRunId;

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
      className="conversation-workspace flex h-full min-h-0 flex-col"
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
      <div className="flex h-full min-h-0 min-w-0 flex-1 overflow-hidden bg-transparent">
        <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col bg-transparent">
          <header className="conversation-header sticky top-0 z-20 flex min-h-13 shrink-0 items-center gap-2.5">
            <div className="flex min-w-0 flex-1 items-center gap-2">
              <MessageSquareText aria-hidden="true" className="hidden size-4 shrink-0 text-muted-foreground lg:block" />
              <h1 className="truncate text-[14.5px] font-semibold tracking-tight text-foreground" id="agent-page-title">
                {sessionTitle}
              </h1>
              {capabilities && capabilities.status !== "collaboration_ready" ? (
                <span
                  className={cn(
                    "hidden shrink-0 items-center gap-1 rounded-full border px-2 py-0.5 text-[10.5px] font-medium sm:inline-flex",
                    capabilities.status === "legacy_backend"
                      ? "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300"
                      : "border-border bg-muted text-muted-foreground",
                  )}
                  title={capabilities.status_message}
                >
                  {capabilities.status === "legacy_backend" ? "服务版本需更新" : "仅单智能体"}
                </span>
              ) : null}
              {workspace.isRunning ? (
                <p
                  className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-border bg-muted px-2.5 py-0.5 text-[11px] font-medium text-foreground"
                  role="status"
                >
                  <span aria-hidden="true" className="size-1.5 animate-pulse rounded-full bg-primary" />
                  {workspace.isStopping ? "正在停止任务…" : "正在处理"}
                </p>
              ) : null}
            </div>
            <div className="flex items-center gap-1">
              {isEmptyWelcome && capabilities?.status === "collaboration_ready" ? (
                <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-muted/60 px-2.5 py-0.5 text-[11.5px] text-muted-foreground" title={capabilities.status_message}>
                  <span className="size-1.5 rounded-full bg-emerald-500" />
                  多智能体协作可用
                </span>
              ) : null}
              {workspace.messages.length > 0 ? (
                <AgentSessionActions
                  isFavorite={favoriteSessionIds.includes(sessionId)}
                  messages={workspace.messages}
                  onToggleFavorite={() => toggleFavoriteSession(sessionId)}
                  sessionId={sessionId}
                  title={sessionTitle}
                />
              ) : null}
              {!isEmptyWelcome && workspace.artifacts.length > 0 ? (
                <Button
                  aria-expanded={inspectorOpen}
                  aria-label={inspectorOpen ? "收起产物栏" : "展开产物栏"}
                  className={cn(
                    "inline-flex h-7.5 gap-1.5 rounded-lg px-2.5 text-xs",
                    inspectorOpen && "border-input bg-muted text-foreground",
                  )}
                  onClick={() => setInspectorOpen((value) => !value)}
                  size="sm"
                  title={inspectorOpen ? "收起产物栏" : "展开产物栏"}
                  variant={inspectorOpen ? "outline" : "ghost"}
                >
                  {inspectorOpen ? <PanelRightClose aria-hidden="true" className="size-3.5" /> : <PanelRightOpen aria-hidden="true" className="size-3.5" />}
                  <span className="hidden sm:inline">产物</span>
                  <span className="rounded bg-muted px-1.5 py-0.2 font-mono text-[10.5px] font-semibold text-foreground tabular-nums">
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
                      setInspectorOpen(false);
                      setSelectedMemberRunId(memberRunId);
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

        {selectedMemberRunId && tracked ? (
          <MemberDetailDrawer
            canCancel={Boolean(tracked.allowed_actions?.includes("cancel_member"))}
            cancelling={sessionTask.pendingAction}
            memberRunId={selectedMemberRunId}
            onCancelMember={sessionTask.cancelMember}
            onClose={() => setSelectedMemberRunId(null)}
            taskId={tracked.task_id}
          />
        ) : showInspector ? (
          <LiveInspectorDrawer
            artifacts={workspace.artifacts}
            onClose={() => setInspectorOpen(false)}
          />
        ) : null}
      </div>
    </section>
  );
}

function LiveInspectorDrawer({
  artifacts,
  onClose,
}: {
  artifacts: Artifact[];
  onClose: () => void;
}) {
  return (
    <>
      <div
        aria-hidden="true"
        className="fixed inset-0 z-30 bg-black/25 backdrop-blur-xs lg:hidden"
        onClick={onClose}
      />
      <aside
        aria-label="会话产物"
        className="fixed inset-y-0 right-0 z-40 flex h-full w-[min(92vw,340px)] shrink-0 flex-col border-l border-border bg-card shadow-2xl animate-in fade-in slide-in-from-right-4 duration-200 lg:static lg:w-[308px] lg:bg-sidebar/40 lg:shadow-none"
      >
        <div className="flex min-h-13 shrink-0 items-center justify-between gap-2 border-b border-border px-4">
          <div className="flex items-center gap-2">
            <strong className="text-[13px] font-semibold tracking-tight text-foreground">
              会话产物
            </strong>
            <span className="rounded-md border border-border bg-card px-1.5 py-0.2 font-mono text-[10.5px] font-medium text-muted-foreground tabular-nums">
              {artifacts.length}
            </span>
          </div>
          <Button aria-label="关闭产物面板" onClick={onClose} size="icon-xs" variant="ghost">
            <X aria-hidden="true" className="size-3.5" />
          </Button>
        </div>

        <ul className="min-h-0 flex-1 space-y-2.5 overflow-y-auto p-3.5">
          {artifacts.map((artifact) => (
            <ArtifactCard artifact={artifact} key={artifact.artifact_id} />
          ))}
        </ul>
      </aside>
    </>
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
