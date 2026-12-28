import {
  Check,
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
  triggerClassName: string;
  badgeClassName: string;
}

export const PERMISSION_MODE_OPTIONS: readonly PermissionModeOption[] = [
  {
    value: "ask",
    label: "默认确认",
    description: "写文件、Shell、浏览器与数据库写入每次执行前询问确认",
    icon: ShieldCheck,
    triggerClassName: "text-muted-foreground hover:bg-muted hover:text-foreground",
    badgeClassName: "bg-muted text-muted-foreground",
  },
  {
    value: "auto_edit",
    label: "工作区自动",
    description: "自动放行文件、产物、Git 与浏览器操作；Shell 与数据库写入仍需确认",
    icon: Shield,
    triggerClassName: "bg-primary-soft text-primary hover:bg-primary/15",
    badgeClassName: "bg-primary-soft text-primary",
  },
  {
    value: "full_access",
    label: "完全自动",
    description: "当前所有已授权工具自动执行，无需逐次确认（仍受权限与沙箱约束）",
    icon: ShieldAlert,
    triggerClassName: "bg-amber-500/12 text-amber-700 hover:bg-amber-500/18 dark:text-amber-300",
    badgeClassName: "bg-amber-500/12 text-amber-700 dark:text-amber-300",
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
            className={cn(
              "h-8 gap-1.5 rounded-lg px-2 text-xs font-medium transition-colors",
              current.triggerClassName,
            )}
            disabled={disabled}
            title={`执行权限：${current.label} — ${current.description}`}
            type="button"
            variant="ghost"
          >
            <CurrentIcon aria-hidden="true" className="size-3.5 shrink-0" />
            <span>{current.label}</span>
            <ChevronDown aria-hidden="true" className="size-3 shrink-0 opacity-65" />
          </Button>
        }
      />
      <PopoverContent
        align="start"
        className="liquid-glass w-76 max-w-[calc(100vw-20px)] rounded-xl p-1.5"
        side="top"
        sideOffset={8}
      >
        <div className="px-2 pt-1 pb-1.5">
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
                  "flex w-full items-start gap-2.5 rounded-lg px-2 py-2 text-left transition-colors",
                  selected
                    ? "bg-muted text-foreground"
                    : "text-foreground/85 hover:bg-muted/60",
                )}
                key={option.value}
                onClick={() => {
                  onChange(option.value);
                  setOpen(false);
                }}
                role="radio"
                type="button"
              >
                <span
                  className={cn(
                    "mt-0.5 grid size-6 shrink-0 place-items-center rounded-md",
                    option.badgeClassName,
                  )}
                >
                  <Icon aria-hidden="true" className="size-3.5" />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium">{option.label}</span>
                    {selected ? (
                      <Check aria-hidden="true" className="size-3.5 shrink-0 text-foreground" />
                    ) : null}
                  </span>
                  <span className="mt-0.5 block text-[11.5px] leading-relaxed text-muted-foreground">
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
