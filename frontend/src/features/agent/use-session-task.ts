import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import {
  type TaskRecord,
  cancelQueuedTaskInstruction,
  cancelTask,
  cancelTaskMember,
  decideTaskConfirmation,
  listSessionTasks,
  getTaskDetail,
  pauseTask,
  retryTaskStep,
  submitTaskInstruction,
} from "@/lib/api/tasks";

function generateRequestId(prefix: string): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

export function useSessionTask(sessionId: string, taskId?: string) {
  const queryClient = useQueryClient();
  const [actionError, setActionError] = useState<string | null>(null);
  const activeSessionRef = useRef(sessionId);

  useEffect(() => {
    activeSessionRef.current = sessionId;
    setActionError(null);
  }, [sessionId]);

  const tasksQuery = useQuery({
    queryKey: ["session-tasks", sessionId],
    queryFn: () => listSessionTasks(sessionId),
    refetchInterval: (q) => q.state.data?.items.some((item) => item.status === "running") ? 1200 : false,
    enabled: Boolean(sessionId),
    retry: false,
  });

  const current = useQuery({
    queryKey: ["session-tasks", sessionId, taskId],
    queryFn: () => getTaskDetail(taskId!),
    enabled: Boolean(sessionId && taskId),
    refetchInterval: (q) => q.state.data?.task.status === "running" ? 900 : false,
    retry: false,
  });
  const activeTask: TaskRecord | null = taskId
    ? current.data?.task.session_id === sessionId ? current.data.task : null
    : tasksQuery.data?.items?.[0] ?? null;
  const source = taskId ? current : tasksQuery;
  const pause = useMutation({
    mutationFn: ({ id }: { id: string; originSessionId: string }) => pauseTask(id),
    onSuccess: (_, vars) => refreshSessionTasks(vars.originSessionId),
    onError: (err, vars) => handleMutationError(err, vars.originSessionId),
  });

  async function refreshSessionTasks(targetSessionId: string) {
    await queryClient.invalidateQueries({ queryKey: ["session-tasks", targetSessionId] });
  }

  function handleMutationError(err: unknown, targetSessionId: string) {
    if (activeSessionRef.current !== targetSessionId) return;
    const msg = err instanceof Error ? err.message : "任务操作失败，已刷新最新状态";
    setActionError(msg);
    void refreshSessionTasks(targetSessionId);
  }

  const amendMutation = useMutation({
    mutationFn: async ({ taskId, content }: { taskId: string; content: string; originSessionId: string }) =>
      submitTaskInstruction(taskId, {
        client_request_id: generateRequestId("amend"),
        kind: "amend",
        content,
      }),
    onSuccess: (res, vars) => {
      if (activeSessionRef.current !== vars.originSessionId) return;
      setActionError(null);
      queryClient.setQueryData(["session-tasks", vars.originSessionId, res.task.task_id], { task: res.task });
      queryClient.setQueryData(["session-tasks", vars.originSessionId], {
        items: [res.task],
        total: 1,
      });
    },
    onError: (err, vars) => handleMutationError(err, vars.originSessionId),
  });

  const queueMutation = useMutation({
    mutationFn: async ({ taskId, content }: { taskId: string; content: string; originSessionId: string }) =>
      submitTaskInstruction(taskId, {
        client_request_id: generateRequestId("queue"),
        kind: "queue",
        content,
      }),
    onSuccess: (res, vars) => {
      if (activeSessionRef.current !== vars.originSessionId) return;
      setActionError(null);
      queryClient.setQueryData(["session-tasks", vars.originSessionId, res.task.task_id], { task: res.task });
      queryClient.setQueryData(["session-tasks", vars.originSessionId], {
        items: [res.task],
        total: 1,
      });
    },
    onError: (err, vars) => handleMutationError(err, vars.originSessionId),
  });

  const cancelQueuedMutation = useMutation({
    mutationFn: async ({ taskId, instructionId }: { taskId: string; instructionId: string; originSessionId: string }) =>
      cancelQueuedTaskInstruction(taskId, instructionId),
    onSuccess: (res, vars) => {
      if (activeSessionRef.current !== vars.originSessionId) return;
      setActionError(null);
      queryClient.setQueryData(["session-tasks", vars.originSessionId, res.task.task_id], { task: res.task });
      queryClient.setQueryData(["session-tasks", vars.originSessionId], {
        items: [res.task],
        total: 1,
      });
    },
    onError: (err, vars) => handleMutationError(err, vars.originSessionId),
  });

  const retryStepMutation = useMutation({
    mutationFn: async ({ taskId, stepId }: { taskId: string; stepId: string; originSessionId: string }) =>
      retryTaskStep(taskId, stepId),
    onSuccess: (res, vars) => {
      if (activeSessionRef.current !== vars.originSessionId) return;
      setActionError(null);
      queryClient.setQueryData(["session-tasks", vars.originSessionId, res.task.task_id], { task: res.task });
      queryClient.setQueryData(["session-tasks", vars.originSessionId], {
        items: [res.task],
        total: 1,
      });
    },
    onError: (err, vars) => handleMutationError(err, vars.originSessionId),
  });

  const cancelTaskMutation = useMutation({
    mutationFn: async ({ taskId }: { taskId: string; originSessionId: string }) => cancelTask(taskId),
    onSuccess: (res, vars) => {
      if (activeSessionRef.current !== vars.originSessionId) return;
      setActionError(null);
      queryClient.setQueryData(["session-tasks", vars.originSessionId, res.task.task_id], { task: res.task });
      queryClient.setQueryData(["session-tasks", vars.originSessionId], {
        items: [res.task],
        total: 1,
      });
    },
    onError: (err, vars) => handleMutationError(err, vars.originSessionId),
  });

  const confirmMutation = useMutation({
    mutationFn: async ({
      taskId,
      confirmationId,
      approved,
    }: {
      taskId: string;
      confirmationId: string;
      approved: boolean;
      originSessionId: string;
    }) => decideTaskConfirmation(taskId, confirmationId, approved),
    onSuccess: (res, vars) => {
      if (activeSessionRef.current !== vars.originSessionId) return;
      if (!res.consumed) {
        setActionError("该确认票据已消费或已失效，已同步最新任务状态。");
      } else {
        setActionError(null);
      }
      queryClient.setQueryData(["session-tasks", vars.originSessionId, res.task.task_id], { task: res.task });
      queryClient.setQueryData(["session-tasks", vars.originSessionId], {
        items: [res.task],
        total: 1,
      });
    },
    onError: (err, vars) => handleMutationError(err, vars.originSessionId),
  });

  const cancelMemberMutation = useMutation({
    mutationFn: async ({ taskId, memberRunId }: { taskId: string; memberRunId: string; originSessionId: string }) =>
      cancelTaskMember(taskId, memberRunId),
    onSuccess: (res, vars) => {
      if (activeSessionRef.current !== vars.originSessionId) return;
      setActionError(null);
      queryClient.setQueryData(["session-tasks", vars.originSessionId, res.task.task_id], { task: res.task });
      queryClient.setQueryData(["session-tasks", vars.originSessionId], {
        items: [res.task],
        total: 1,
      });
      void queryClient.invalidateQueries({ queryKey: ["task-member-detail", res.task.task_id, vars.memberRunId] });
    },
    onError: (err, vars) => handleMutationError(err, vars.originSessionId),
  });

  const pendingAction =
    pause.isPending ||
    amendMutation.isPending ||
    queueMutation.isPending ||
    cancelQueuedMutation.isPending ||
    retryStepMutation.isPending ||
    cancelTaskMutation.isPending ||
    confirmMutation.isPending ||
    cancelMemberMutation.isPending;

  return {
    activeTask,
    pauseTask: () => activeTask && pause.mutate({ id: activeTask.task_id, originSessionId: sessionId }),
    loading: source.isPending,
    loadError: source.isError
      ? source.error instanceof Error
        ? source.error.message
        : "加载任务状态失败"
      : null,
    actionError,
    clearActionError: () => setActionError(null),
    pendingAction,
    refresh: () => refreshSessionTasks(sessionId),
    amend: (content: string) => {
      if (!activeTask || pendingAction) return;
      amendMutation.mutate({ taskId: activeTask.task_id, content, originSessionId: sessionId });
    },
    queue: (content: string) => {
      if (!activeTask || pendingAction) return;
      queueMutation.mutate({ taskId: activeTask.task_id, content, originSessionId: sessionId });
    },
    cancelQueued: (instructionId: string) => {
      if (!activeTask || pendingAction) return;
      cancelQueuedMutation.mutate({ taskId: activeTask.task_id, instructionId, originSessionId: sessionId });
    },
    retryStep: (stepId: string) => {
      if (!activeTask || pendingAction) return;
      retryStepMutation.mutate({ taskId: activeTask.task_id, stepId, originSessionId: sessionId });
    },
    stopTask: () => {
      if (!activeTask || pendingAction) return;
      cancelTaskMutation.mutate({ taskId: activeTask.task_id, originSessionId: sessionId });
    },
    cancelMember: (memberRunId: string) => {
      if (!activeTask || pendingAction) return;
      cancelMemberMutation.mutate({ taskId: activeTask.task_id, memberRunId, originSessionId: sessionId });
    },
    decideConfirmation: (confirmationId: string, approved: boolean) => {
      if (!activeTask || pendingAction) return;
      confirmMutation.mutate({
        taskId: activeTask.task_id,
        confirmationId,
        approved,
        originSessionId: sessionId,
      });
    },
  };
}
