import {
  ChevronDown,
  Shield,
  ShieldAlert,
  ShieldCheck,
  type LucideIcon,
} from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import type { PermissionMode } from "@/lib/api/schemas";
import { cn } from "@/lib/utils";

export interface PermissionModeOption {
  value: PermissionMode;
  label: string;
  description: string;
  icon: LucideIcon;
  dotClassName: string;
}

export const PERMISSION_MODE_OPTIONS: readonly PermissionModeOption[] = [
  {
    value: "ask",
    label: "默认确认",
    description: "写文件、Shell、浏览器与数据库写入每次执行前询问确认",
    icon: ShieldCheck,
    dotClassName: "bg-muted-foreground/50",
  },
  {
    value: "auto_edit",
    label: "工作区自动",
    description: "自动放行文件、产物、Git 与浏览器操作；Shell 与数据库写入仍需确认",
    icon: Shield,
    dotClassName: "bg-primary",
  },
  {
    value: "full_access",
    label: "完全自动",
    description: "当前所有已授权工具自动执行，无需逐次确认（仍受权限与沙箱约束）",
    icon: ShieldAlert,
    dotClassName: "bg-foreground",
  },
] as const;

interface PermissionModeSelectorProps {
  value: PermissionMode;
  onChange: (mode: PermissionMode) => void;
  disabled?: boolean;
}

export function PermissionModeSelector({
  value,
  onChange,
  disabled = false,
}: PermissionModeSelectorProps) {
  const [open, setOpen] = useState(false);
  const current = PERMISSION_MODE_OPTIONS.find((item) => item.value === value)
    ?? PERMISSION_MODE_OPTIONS[0]!;
  const CurrentIcon = current.icon;

  return (
    <Popover onOpenChange={setOpen} open={open}>
      <PopoverTrigger
        render={
          <Button
            aria-label={`执行权限模式：${current.label}`}
            className="h-[26px] gap-1.5 rounded-full px-2 text-[12px] font-medium text-muted-foreground transition-colors hover:bg-foreground/[0.05] hover:text-foreground dark:hover:bg-white/[0.07]"
            disabled={disabled}
            title={`执行权限：${current.label} — ${current.description}`}
            type="button"
            variant="ghost"
          >
            <CurrentIcon aria-hidden="true" className="size-3.5 shrink-0 opacity-80" />
            <span className={cn(value !== "ask" && "text-foreground")}>{current.label}</span>
            {value !== "ask" ? (
              <span
                aria-hidden="true"
                className={cn("size-1.5 shrink-0 rounded-full", current.dotClassName)}
              />
            ) : null}
            <ChevronDown aria-hidden="true" className="size-3 shrink-0 opacity-60" />
          </Button>
        }
      />
      <PopoverContent
        align="start"
        className="liquid-glass w-76 max-w-[calc(100vw-20px)] rounded-2xl p-1.5"
        side="top"
        sideOffset={8}
      >
        <div className="px-2.5 pt-1.5 pb-1.5">
          <p className="text-xs font-semibold text-foreground">工具执行权限</p>
          <p className="mt-0.5 text-[11px] text-muted-foreground">
            控制高风险工具是否需要每次手动确认
          </p>
        </div>
        <div className="space-y-0.5" role="radiogroup" aria-label="工具执行权限模式">
          {PERMISSION_MODE_OPTIONS.map((option) => {
            const Icon = option.icon;
            const selected = option.value === current.value;
            return (
              <button
                aria-checked={selected}
                className={cn(
                  "flex w-full items-start gap-2.5 rounded-xl px-2.5 py-2 text-left transition-colors",
                  selected
                    ? "bg-muted text-foreground"
                    : "text-foreground/85 hover:bg-muted/55",
                )}
                key={option.value}
                onClick={() => {
                  onChange(option.value);
                  setOpen(false);
                }}
                role="radio"
                type="button"
              >
                <span className="relative mt-0.5 grid size-6.5 shrink-0 place-items-center rounded-lg border border-border bg-card text-foreground/80">
                  <Icon aria-hidden="true" className="size-3.5" />
                  {option.value !== "ask" ? (
                    <span
                      aria-hidden="true"
                      className={cn(
                        "absolute -top-0.5 -right-0.5 size-1.5 rounded-full ring-2 ring-popover",
                        option.dotClassName,
                      )}
                    />
                  ) : null}
                </span>
                <span className="min-w-0 flex-1">
                  <span className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium text-foreground">{option.label}</span>
                    <span aria-hidden="true" className="bui-radio-dot" data-checked={selected} />
                  </span>
                  <span className="mt-0.5 block text-[11px] leading-relaxed text-muted-foreground">
                    {option.description}
                  </span>
                </span>
              </button>
            );
          })}
        </div>
      </PopoverContent>
    </Popover>
  );
}
