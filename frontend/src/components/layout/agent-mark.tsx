import { cn } from "@/lib/utils";

export function AgentMark({ className }: { className?: string }) {
  return (
    <span aria-hidden="true" className={cn("agent-mark", className)}>
      <svg fill="none" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <linearGradient id="harness-node-grad" x1="4" x2="20" y1="4" y2="20" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="#e0f2fe" />
            <stop offset="50%" stopColor="#7dd3fc" />
            <stop offset="100%" stopColor="#38bdf8" />
          </linearGradient>
        </defs>
        <path
          d="M9.6 9.6 14.4 14.4M14.4 9.6 9.6 14.4"
          stroke="url(#harness-node-grad)"
          strokeLinecap="round"
          strokeOpacity="0.88"
          strokeWidth="1.9"
        />
        <circle cx="7.8" cy="7.8" r="2.35" stroke="#ffffff" strokeWidth="1.9" />
        <circle cx="16.2" cy="16.2" r="2.35" stroke="url(#harness-node-grad)" strokeWidth="1.9" />
        <circle cx="16.2" cy="7.8" r="2.05" stroke="url(#harness-node-grad)" strokeWidth="1.8" />
        <circle cx="7.8" cy="16.2" r="2.05" stroke="#ffffff" strokeOpacity="0.92" strokeWidth="1.8" />
      </svg>
    </span>
  );
}
