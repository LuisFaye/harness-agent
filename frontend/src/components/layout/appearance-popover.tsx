import { Check, Palette, RotateCcw } from "lucide-react";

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
export function AppearancePopover({ collapsed = false }: { collapsed?: boolean }) {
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
        align={collapsed ? "end" : "start"}
        className="liquid-glass w-74 rounded-2xl p-3.5"
        side={collapsed ? "right" : "top"}
        sideOffset={collapsed ? 10 : 8}
      >
        <div className="space-y-3.5">
          <div>
            <div className="flex items-center justify-between gap-2">
              <p className="text-xs font-semibold text-foreground">主题强调色</p>
              {accent !== "cobalt" || thinkingVariant !== "wave" ? (
                <button
                  className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                  onClick={() => {
                    setAccent("cobalt");
                    setThinkingVariant("wave");
                  }}
                  type="button"
                >
                  <RotateCcw aria-hidden="true" className="size-3" />
                  重置
                </button>
              ) : null}
            </div>
            <div className="mt-2 grid grid-cols-6 gap-1.5" role="radiogroup" aria-label="选择主题强调色">
              {ACCENT_PRESETS.map((preset) => {
                const selected = accent === preset.id;
                return (
                  <button
                    aria-checked={selected}
                    aria-label={preset.label}
                    className={cn(
                      "flex flex-col items-center gap-1 rounded-xl p-1.5 transition-colors hover:bg-muted/75",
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
                        "grid size-5.5 place-items-center rounded-full transition-transform duration-150",
                        selected && "scale-110 ring-2 ring-foreground/28 ring-offset-2 ring-offset-popover",
                      )}
                      style={{
                        backgroundImage: `radial-gradient(circle at 32% 28%, color-mix(in srgb, ${preset.swatch} 68%, white 32%), ${preset.swatch} 62%, color-mix(in srgb, ${preset.swatch} 78%, black 22%))`,
                        boxShadow:
                          "inset 0 1px 1.5px rgba(255,255,255,0.42), inset 0 -1px 2px rgba(0,0,0,0.22), 0 1px 2px rgba(0,0,0,0.12)",
                      }}
                    >
                      {selected ? (
                        <Check aria-hidden="true" className="size-3 text-white stroke-[2.6] drop-shadow-2xs" />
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
