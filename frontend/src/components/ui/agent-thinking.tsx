import { type CSSProperties, useEffect, useState } from "react";

import type { ThinkingVariant } from "@/app/theme-provider";
import { cn } from "@/lib/utils";

export type AgentThinkingVariant = ThinkingVariant;
export type AgentThinkingTone = "default" | "subtle" | "accent";

interface AgentThinkingProps {
  variant?: AgentThinkingVariant;
  label?: string;
  tone?: AgentThinkingTone;
  shimmer?: boolean;
  showTimer?: boolean;
  startedAt?: string | number | null;
  className?: string;
}

const TONE_COLOR: Record<AgentThinkingTone, string> = {
  default: "var(--muted-foreground)",
  subtle: "var(--text-tertiary)",
  accent: "var(--primary)",
};

/**
 * 复刻自 BoardUI `AgentThinking` 的智能体思考状态指示器：
 * 支持点波 (wave)、点旋转 (spin)、星星 (stars)、无限 (infinity) 四种动效变体，
 * 搭配 100deg 流光文字与实时 tabular-nums 计时器。
 */
export function AgentThinking({
  variant = "wave",
  label = "思考中",
  tone,
  shimmer = true,
  showTimer = true,
  startedAt = null,
  className,
}: AgentThinkingProps) {
  const resolvedTone: AgentThinkingTone = tone ?? (variant === "stars" ? "subtle" : "default");
  const toneVar = TONE_COLOR[resolvedTone];
  const elapsedSeconds = useElapsedSeconds(showTimer, startedAt);

  return (
    <div
      className={cn("inline-flex max-w-full items-center gap-2.5 px-1", className)}
      role="status"
      style={
        {
          color: toneVar,
          "--bui-agent-thinking-tone": toneVar,
        } as CSSProperties
      }
    >
      <AgentThinkingIndicator variant={variant} />
      <span
        aria-label={label}
        className={cn(
          "truncate text-[13px] leading-5 font-medium",
          shimmer && "bui-agent-thinking-label shimmer-text",
        )}
      >
        {label}
      </span>
      {showTimer ? (
        <span className="shrink-0 font-mono text-[11.5px] leading-4 text-(--text-tertiary) tabular-nums">
          {elapsedSeconds.toFixed(1)}s
        </span>
      ) : null}
    </div>
  );
}

export function AgentThinkingIndicator({
  variant = "wave",
  className,
}: {
  variant?: AgentThinkingVariant;
  className?: string | undefined;
}) {
  if (variant === "wave") {
    return <DotWaveIndicator className={className} />;
  }
  if (variant === "spin") {
    return <DotSpinIndicator className={className} />;
  }
  if (variant === "stars") {
    return <StarsIndicator className={className} />;
  }
  return <InfinityIndicator className={className} />;
}

/** 3×3 点阵对角波纹（BoardUI `wave` 变体） */
function DotWaveIndicator({ className }: { className?: string | undefined }) {
  const [step, setStep] = useState(0);

  useEffect(() => {
    const timer = window.setInterval(() => {
      setStep((current) => (current + 1) % 8);
    }, 115);
    return () => window.clearInterval(timer);
  }, []);

  return (
    <span
      aria-hidden="true"
      className={cn("grid shrink-0", className)}
      style={{ gridTemplateColumns: "repeat(3, 4px)", gap: "2px" }}
    >
      {Array.from({ length: 9 }, (_, index) => {
        const row = Math.floor(index / 3);
        const col = index % 3;
        const diag = row + col; // 0..4
        const distance = Math.min(Math.abs(step - diag), Math.abs(step - 8 - diag));
        const opacity = distance === 0 ? 1 : distance === 1 ? 0.56 : distance === 2 ? 0.26 : 0.14;
        return (
          <span
            className="rounded-[1px] bg-current"
            key={index}
            style={{
              width: "4px",
              height: "4px",
              opacity,
              transition: "opacity 220ms ease",
            }}
          />
        );
      })}
    </span>
  );
}

/** 3×3 外圈轨道彗星旋转（BoardUI `spin` 变体） */
const ORBIT_INDICES = [0, 1, 2, 5, 8, 7, 6, 3] as const;

function DotSpinIndicator({ className }: { className?: string | undefined }) {
  const [head, setHead] = useState(0);

  useEffect(() => {
    const timer = window.setInterval(() => {
      setHead((current) => (current + 1) % ORBIT_INDICES.length);
    }, 95);
    return () => window.clearInterval(timer);
  }, []);

  return (
    <span
      aria-hidden="true"
      className={cn("grid shrink-0", className)}
      style={{ gridTemplateColumns: "repeat(3, 4px)", gap: "2px" }}
    >
      {Array.from({ length: 9 }, (_, index) => {
        if (index === 4) {
          const centerOpacity = head % 4 < 2 ? 0.34 : 0.18;
          return (
            <span
              className="rounded-[1px] bg-current"
              key={index}
              style={{
                width: "4px",
                height: "4px",
                opacity: centerOpacity,
                transition: "opacity 220ms ease",
              }}
            />
          );
        }
        const orbitPos = ORBIT_INDICES.indexOf(index as (typeof ORBIT_INDICES)[number]);
        const lag = (head - orbitPos + ORBIT_INDICES.length) % ORBIT_INDICES.length;
        const opacity = lag === 0 ? 1 : lag === 1 ? 0.72 : lag === 2 ? 0.44 : lag === 3 ? 0.24 : 0.12;
        return (
          <span
            className="rounded-[1px] bg-current"
            key={index}
            style={{
              width: "4px",
              height: "4px",
              opacity,
              transition: "opacity 220ms ease",
            }}
          />
        );
      })}
    </span>
  );
}

/** 四角星群交错闪烁（BoardUI `stars` 变体） */
const STAR_SPECS = [
  { left: "1px", top: "2px", size: 7.4, delay: "0s" },
  { left: "11px", top: "1px", size: 6.2, delay: "0.196s" },
  { left: "6.5px", top: "8px", size: 7.7, delay: "0.392s" },
  { left: "13px", top: "11.5px", size: 6.4, delay: "0.588s" },
  { left: "1.5px", top: "13px", size: 5.6, delay: "0.784s" },
] as const;

function StarsIndicator({ className }: { className?: string | undefined }) {
  return (
    <span
      aria-hidden="true"
      className={cn("bui-agent-thinking-stars relative block shrink-0", className)}
      style={{ width: "21px", height: "21px" }}
    >
      {STAR_SPECS.map((star, index) => (
        <svg
          className="bui-agent-thinking-star absolute"
          key={index}
          style={{
            left: star.left,
            top: star.top,
            width: `${star.size}px`,
            height: `${star.size}px`,
            animationDuration: "1.4s",
            animationDelay: star.delay,
          }}
          viewBox="0 0 24 24"
        >
          <path
            d="M12 0C13 7 17 11 24 12C17 13 13 17 12 24C11 17 7 13 0 12C7 11 11 7 12 0Z"
            fill="currentColor"
          />
        </svg>
      ))}
    </span>
  );
}

/** 无限轨道彗星流光（BoardUI `infinity` 变体） */
const INFINITY_PATH = "M28 14C33 5 47 5 47 14C47 23 33 23 28 14C23 5 9 5 9 14C9 23 23 23 28 14Z";

function InfinityIndicator({ className }: { className?: string | undefined }) {
  return (
    <svg
      aria-hidden="true"
      className={cn("shrink-0", className)}
      style={{ width: "32px", height: "16px", margin: "0 -4px" }}
      viewBox="0 0 56 28"
    >
      <path
        d={INFINITY_PATH}
        fill="none"
        opacity="0.16"
        stroke="currentColor"
        strokeWidth="2.75"
      />
      <path
        className="bui-agent-thinking-comet"
        d={INFINITY_PATH}
        fill="none"
        pathLength={100}
        stroke="currentColor"
        strokeDasharray="11 89"
        strokeLinecap="round"
        strokeWidth="2.75"
        style={{ animationDuration: "1.2s" }}
      />
    </svg>
  );
}

export function useElapsedSeconds(enabled: boolean, startedAt?: string | number | null): number {
  const [elapsed, setElapsed] = useState(0);

  useEffect(() => {
    if (!enabled) {
      setElapsed(0);
      return;
    }
    const parsedStart = typeof startedAt === "number"
      ? startedAt
      : typeof startedAt === "string"
        ? Date.parse(startedAt)
        : NaN;
    const origin = Number.isFinite(parsedStart) ? parsedStart : Date.now();

    const update = () => {
      setElapsed(Math.max(0, (Date.now() - origin) / 1000));
    };
    update();
    const timer = window.setInterval(update, 100);
    return () => window.clearInterval(timer);
  }, [enabled, startedAt]);

  return elapsed;
}
