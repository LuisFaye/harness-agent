import { useEffect, useMemo, useRef, useState } from "react";

import { cn } from "@/lib/utils";

export type AgentProgressStepStatus =
  | "completed"
  | "running"
  | "pending"
  | "failed"
  | "warning"
  | "invalidated";

interface AgentProgressProps {
  steps: string[];
  stepDuration?: number;
  completionDelay?: number;
  onFinished?: () => void;
  defaultMinimized?: boolean;
  completedLabel?: string;
  className?: string;
}

/**
 * 复刻自 BoardUI Pro `AgentProgress`（智能体任务进度）：
 * - 可折叠卡片（展开态柔和交错步骤列表 ↔ 最小化态 44px 紧凑进度条）
 * - 左上角持久化圆形总进度环（折叠与展开间保持连续进度）
 * - 已完成步骤：实心浅灰圆勾选 + 横线划除动画
 * - 进行中步骤：圆角胶囊边框 + 同步环形迷你进度 + 100deg 流光文字
 * - 待执行步骤：精致虚线圆环
 */
export function AgentProgress({
  steps,
  stepDuration = 2400,
  completionDelay = 1000,
  onFinished,
  defaultMinimized = false,
  completedLabel = "全部步骤已完成",
  className,
}: AgentProgressProps) {
  const [minimized, setMinimized] = useState(defaultMinimized);
  const [activeIndex, setActiveIndex] = useState(0);
  const [stepProgress, setStepProgress] = useState(0);
  const finishedRef = useRef(false);
  const onFinishedRef = useRef(onFinished);
  onFinishedRef.current = onFinished;

  const totalSteps = steps.length;
  const isCompleted = totalSteps === 0 || activeIndex >= totalSteps;
  const remainingSteps = Math.max(0, totalSteps - activeIndex);
  const overallRatio = totalSteps === 0
    ? 1
    : isCompleted
      ? 1
      : Math.min(1, (activeIndex + stepProgress) / totalSteps);

  useEffect(() => {
    setActiveIndex(0);
    setStepProgress(0);
    finishedRef.current = false;
  }, [steps]);

  useEffect(() => {
    if (totalSteps === 0) return;

    if (activeIndex >= totalSteps) {
      if (finishedRef.current) return;
      const timer = window.setTimeout(() => {
        finishedRef.current = true;
        onFinishedRef.current?.();
      }, completionDelay);
      return () => window.clearTimeout(timer);
    }

    const start = performance.now();
    const tick = window.setInterval(() => {
      const elapsed = performance.now() - start;
      const ratio = Math.min(1, elapsed / Math.max(200, stepDuration));
      setStepProgress(ratio);
      if (ratio >= 1) {
        window.clearInterval(tick);
        setStepProgress(0);
        setActiveIndex((current) => current + 1);
      }
    }, 50);

    return () => window.clearInterval(tick);
  }, [activeIndex, completionDelay, stepDuration, totalSteps]);

  const currentStepTitle = useMemo(
    () => (activeIndex < totalSteps ? steps[activeIndex] ?? "" : ""),
    [activeIndex, steps, totalSteps],
  );

  const expandedHeight = 46 + totalSteps * 38;

  return (
    <div
      className={cn(
        "relative w-[341px] max-w-full overflow-hidden rounded-2xl border border-border bg-card shadow-xs transition-[height] duration-300 ease-[cubic-bezier(0.22,1,0.36,1)]",
        className,
      )}
      style={{ height: minimized ? 44 : expandedHeight }}
    >
      {/* 持久化圆形总进度环：运行中在展开态与最小化态之间保持连续显示 */}
      {!isCompleted ? (
        <span className="pointer-events-none absolute top-[14px] left-[14px] z-20 flex size-4 items-center justify-center">
          <AgentProgressRing ratio={overallRatio} size={16} strokeWidth={2.5} />
        </span>
      ) : null}

      {minimized ? (
        <button
          aria-label="展开步骤"
          className="group absolute inset-0 flex w-full cursor-pointer items-center gap-2 px-3 py-1.5 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring"
          data-testid="agent-progress-minimized"
          onClick={() => setMinimized(false)}
          type="button"
        >
          {!isCompleted ? <span aria-hidden="true" className="w-5 shrink-0" /> : null}
          {isCompleted ? (
            <span className="agent-progress-counter truncate text-[13.5px] font-medium text-muted-foreground">
              {completedLabel}
            </span>
          ) : (
            <span className="flex min-w-0 flex-1 items-center gap-1.5 overflow-hidden">
              <span
                className="agent-progress-counter shrink-0 text-[13px] font-medium text-muted-foreground tabular-nums"
                key={remainingSteps}
              >
                还剩 {remainingSteps} 步
              </span>
              <AgentProgressArrowIcon className="shrink-0 text-(--agent-progress-icon)" />
              <span className="min-w-0 flex-1 truncate text-[13px] font-medium group-hover:[mask-image:linear-gradient(to_right,#000_0%,#000_70%,transparent_96%)]">
                <span className="agent-progress-loading-text inline-block">
                  {currentStepTitle}
                </span>
              </span>
            </span>
          )}
        </button>
      ) : (
        <div
          className="px-2.5 pt-2.5 pb-2.5"
          data-testid="agent-progress-expanded"
        >
          <div className="flex h-5 w-full items-center justify-between gap-2 pl-1">
            <div className="flex min-w-0 items-center">
              {!isCompleted ? <span aria-hidden="true" className="w-6 shrink-0" /> : null}
              <span
                className="agent-progress-counter truncate text-[13px] font-medium text-muted-foreground tabular-nums"
                key={isCompleted ? "done" : remainingSteps}
              >
                {isCompleted ? completedLabel : `还剩 ${remainingSteps} 步`}
              </span>
            </div>
            <button
              aria-label="最小化步骤"
              className="grid size-5 shrink-0 place-items-center rounded-sm transition-opacity duration-200 hover:opacity-75 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              onClick={() => setMinimized(true)}
              title="最小化步骤"
              type="button"
            >
              <AgentProgressMinimizeIcon />
            </button>
          </div>

          <ol className="mt-2.5 flex flex-col gap-1.5">
            {steps.map((title, index) => {
              const status: AgentProgressStepStatus = index < activeIndex
                ? "completed"
                : index === activeIndex
                  ? "running"
                  : "pending";
              const isRunning = status === "running";
              const isDone = status === "completed";

              return (
                <li
                  className={cn(
                    "animate-ui-enter relative flex h-8 w-full items-center gap-2 rounded-full transition-[padding] duration-200",
                    isRunning ? "px-2.5" : "px-1",
                  )}
                  key={`${index}:${title}`}
                  style={{ animationDelay: `${index * 40}ms` }}
                >
                  {isRunning ? (
                    <span
                      aria-hidden="true"
                      className="pointer-events-none absolute inset-0 rounded-full border border-border bg-card shadow-2xs dark:bg-[#2c2c2c]"
                    />
                  ) : null}
                  <AgentProgressStepIcon
                    status={status}
                    stepProgress={isRunning ? stepProgress : undefined}
                  />
                  <span className="relative min-w-0 truncate text-[13.5px] leading-5 font-medium">
                    {isRunning ? (
                      <span className="agent-progress-loading-text inline-block">
                        {title}
                      </span>
                    ) : (
                      <span
                        className={cn(
                          "relative inline-block transition-colors duration-300",
                          isDone ? "text-muted-foreground" : "text-muted-foreground/90",
                        )}
                      >
                        {title}
                        {isDone ? (
                          <span
                            aria-hidden="true"
                            className="agent-progress-strike absolute top-1/2 right-0 left-0 h-px origin-left bg-current"
                          />
                        ) : null}
                      </span>
                    )}
                  </span>
                </li>
              );
            })}
          </ol>
        </div>
      )}
    </div>
  );
}

/** BoardUI 持久化圆形进度环（默认 16px / strokeWidth 2.5） */
export function AgentProgressRing({
  ratio,
  size = 16,
  strokeWidth = 2.5,
  indeterminate = false,
  className,
}: {
  ratio: number;
  size?: number;
  strokeWidth?: number;
  indeterminate?: boolean;
  className?: string | undefined;
}) {
  const clamped = indeterminate ? 0.28 : Math.max(0.06, Math.min(1, ratio));
  const half = size / 2;
  const radius = half - strokeWidth / 2;

  return (
    <svg
      aria-hidden="true"
      className={cn(
        "shrink-0",
        indeterminate ? "agent-progress-ring-indeterminate" : "-rotate-90",
        className,
      )}
      height={size}
      viewBox={`0 0 ${size} ${size}`}
      width={size}
    >
      <circle
        cx={half}
        cy={half}
        fill="none"
        r={radius}
        stroke="var(--border)"
        strokeWidth={strokeWidth}
      />
      <circle
        cx={half}
        cy={half}
        data-progress-ring="true"
        fill="none"
        pathLength={1}
        r={radius}
        stroke="var(--agent-progress-ring)"
        strokeDasharray={`${clamped} 1`}
        strokeDashoffset={0}
        strokeLinecap="round"
        strokeWidth={strokeWidth}
        style={{ transition: indeterminate ? undefined : "stroke-dasharray 320ms cubic-bezier(0.22, 1, 0.36, 1)" }}
      />
    </svg>
  );
}

/** BoardUI 步骤状态图标（已完成实心勾选 / 运行中迷你圆环 / 待执行虚线圆 / 失败 / 警告） */
export function AgentProgressStepIcon({
  status,
  stepProgress,
  className,
}: {
  status: AgentProgressStepStatus;
  stepProgress?: number | undefined;
  className?: string;
}) {
  if (status === "completed") {
    return (
      <svg
        aria-hidden="true"
        className={cn("size-[15px] shrink-0", className)}
        viewBox="0 0 14 14"
      >
        <circle cx="7" cy="7" fill="var(--agent-progress-quaternary)" r="7" />
        <path
          d="M4 7.5 5.646 9.146a.5.5 0 0 0 .708 0L10 5.5"
          fill="none"
          stroke="var(--agent-progress-icon)"
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeWidth="1.5"
        />
      </svg>
    );
  }

  if (status === "running") {
    const hasDeterminate = typeof stepProgress === "number";
    return (
      <AgentProgressRing
        className={className}
        indeterminate={!hasDeterminate}
        ratio={hasDeterminate ? stepProgress : 0.3}
        size={14}
        strokeWidth={1.6}
      />
    );
  }

  if (status === "failed") {
    return (
      <svg
        aria-hidden="true"
        className={cn("size-[15px] shrink-0 text-destructive", className)}
        viewBox="0 0 14 14"
      >
        <circle cx="7" cy="7" fill="currentColor" fillOpacity="0.16" r="7" />
        <path
          d="M5 5l4 4M9 5l-4 4"
          fill="none"
          stroke="currentColor"
          strokeLinecap="round"
          strokeWidth="1.5"
        />
      </svg>
    );
  }

  if (status === "warning" || status === "invalidated") {
    return (
      <svg
        aria-hidden="true"
        className={cn("size-[15px] shrink-0 text-warning", className)}
        viewBox="0 0 15 15"
      >
        <circle
          cx="7.5"
          cy="7.5"
          fill="none"
          r="6.5"
          stroke="currentColor"
          strokeDasharray="2.2 2.2"
          strokeWidth="1.25"
        />
        <circle cx="7.5" cy="7.5" fill="currentColor" r="2" />
      </svg>
    );
  }

  return (
    <svg
      aria-hidden="true"
      className={cn("size-[15px] shrink-0", className)}
      viewBox="0 0 15 15"
    >
      <circle
        cx="7.5"
        cy="7.5"
        fill="none"
        r="6.75"
        stroke="var(--agent-progress-quaternary)"
        strokeDasharray="2 2"
        strokeWidth="1.15"
      />
    </svg>
  );
}

/** BoardUI 标志性的最小化小方块图标 */
export function AgentProgressMinimizeIcon({
  minimized = false,
  className,
}: {
  minimized?: boolean;
  className?: string;
}) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        "relative grid size-[18px] place-items-center rounded-[4px] bg-(--agent-progress-quaternary)/65 transition-colors",
        className,
      )}
    >
      <span
        className={cn(
          "block h-[2px] w-2.5 rounded-[3px] bg-(--agent-progress-icon) transition-transform duration-200",
          minimized ? "translate-y-0" : "translate-y-[3px]",
        )}
      />
      {minimized ? (
        <span className="absolute block h-2.5 w-[2px] rounded-[3px] bg-(--agent-progress-icon)" />
      ) : null}
    </span>
  );
}

/** BoardUI 折叠态右箭头连接符 */
export function AgentProgressArrowIcon({ className }: { className?: string }) {
  return (
    <svg
      aria-hidden="true"
      className={cn("size-3.5 shrink-0", className)}
      fill="none"
      viewBox="0 0 14 14"
    >
      <path
        d="M3 7h8m0 0-3-3m3 3-3 3"
        stroke="currentColor"
        strokeLinecap="round"
        strokeLinejoin="round"
        strokeWidth="1.35"
      />
    </svg>
  );
}
