import { Check, Palette } from "lucide-react";

import {
  ACCENT_PRESETS,
  THINKING_VARIANTS,
  useTheme,
} from "@/app/theme-provider";
import { AgentThinking } from "@/components/ui/agent-thinking";
import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { cn } from "@/lib/utils";

/**
 * 配色与思考动效偏好弹出面板（灵感来自 BoardUI 主题色切换器 + AgentThinking 变体预览）。
 */
export function AppearancePopover() {
  const { accent, setAccent, thinkingVariant, setThinkingVariant } = useTheme();

  return (
    <Popover>
      <PopoverTrigger
        render={
          <Button
            aria-label="配色与思考动效设置"
            size="icon-sm"
            title="配色与思考动效"
            variant="ghost"
          />
        }
      >
        <span className="relative inline-flex items-center justify-center">
          <Palette aria-hidden="true" className="size-3.5" />
          <span
            aria-hidden="true"
            className="absolute -right-0.5 -bottom-0.5 size-1.5 rounded-full ring-1 ring-sidebar"
            style={{ backgroundColor: "var(--accent-cta)" }}
          />
        </span>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="liquid-glass w-72 rounded-xl p-3.5"
        side="top"
        sideOffset={8}
      >
        <div className="space-y-3.5">
          <div>
            <p className="text-xs font-semibold text-foreground">主题强调色</p>
            <div className="mt-2 grid grid-cols-6 gap-1.5" role="radiogroup" aria-label="选择主题强调色">
              {ACCENT_PRESETS.map((preset) => {
                const selected = accent === preset.id;
                return (
                  <button
                    aria-checked={selected}
                    aria-label={preset.label}
                    className={cn(
                      "flex flex-col items-center gap-1 rounded-lg p-1.5 transition-colors hover:bg-muted",
                      selected && "bg-muted",
                    )}
                    key={preset.id}
                    onClick={() => setAccent(preset.id)}
                    role="radio"
                    title={preset.label}
                    type="button"
                  >
                    <span
                      className={cn(
                        "grid size-5 place-items-center rounded-full border border-black/10 transition-transform dark:border-white/15",
                        selected && "scale-110 ring-2 ring-foreground/30 ring-offset-1 ring-offset-popover",
                      )}
                      style={{ backgroundColor: preset.swatch }}
                    >
                      {selected ? (
                        <Check aria-hidden="true" className="size-3 text-white stroke-[2.5]" />
                      ) : null}
                    </span>
                    <span className="text-[10px] text-muted-foreground">{preset.label}</span>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="border-t border-border pt-3">
            <p className="text-xs font-semibold text-foreground">思考动效样式</p>
            <div
              aria-label="选择思考动效样式"
              className="liquid-segmented mt-2 grid w-full grid-cols-4"
              role="radiogroup"
            >
              {THINKING_VARIANTS.map((item) => {
                const selected = thinkingVariant === item.id;
                return (
                  <button
                    aria-checked={selected}
                    aria-selected={selected}
                    className="liquid-segmented-tab min-h-7 px-1 text-[11.5px]"
                    key={item.id}
                    onClick={() => setThinkingVariant(item.id)}
                    role="radio"
                    title={item.description}
                    type="button"
                  >
                    {item.label}
                  </button>
                );
              })}
            </div>

            <div className="mt-2.5 flex items-center justify-between rounded-lg border border-border bg-muted/45 px-2.5 py-2">
              <AgentThinking
                key={thinkingVariant}
                label="智能体思考中"
                showTimer
                tone="default"
                variant={thinkingVariant}
              />
            </div>
          </div>
        </div>
      </PopoverContent>
    </Popover>
  );
}
