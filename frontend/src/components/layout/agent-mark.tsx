import { cn } from "@/lib/utils";

export function AgentMark({ className }: { className?: string }) {
  return (
    <img
      alt=""
      className={cn("size-7 shrink-0 rounded-[7px]", className)}
      src={`${import.meta.env.BASE_URL}favicon.svg`}
    />
  );
}
