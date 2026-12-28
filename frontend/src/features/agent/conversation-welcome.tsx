import { ArrowUpRight, CalendarClock, Compass, Database, FileText } from "lucide-react";
import type { ReactNode } from "react";

import { AgentMark } from "@/components/layout/agent-mark";
import { cn } from "@/lib/utils";

const welcomeSuggestions = [
  {
    icon: FileText,
    iconAccent: "group-hover:border-sky-500/30 group-hover:bg-sky-500/10 group-hover:text-sky-600 dark:group-hover:text-sky-400",
    title: "核对两份材料",
    description: "两位成员分别读取合同与纪要，列出日期金额差异与页码",
    prompt: "分别核对合同和验收纪要，列出交付日期与金额的差异。每条结论标明文件和页码，不确定的地方单独列出。",
  },
  {
    icon: Compass,
    iconAccent: "group-hover:border-violet-500/30 group-hover:bg-violet-500/10 group-hover:text-violet-600 dark:group-hover:text-violet-400",
    title: "审阅项目目录",
    description: "分工核对接口定义、调用端与配置，带行号汇总异常",
    prompt: "审阅已授权代码目录中的接口定义、调用端和配置样例，排查字段名不一致并标出文件路径与行号。",
  },
  {
    icon: Database,
    iconAccent: "group-hover:border-emerald-500/30 group-hover:bg-emerald-500/10 group-hover:text-emerald-600 dark:group-hover:text-emerald-400",
    title: "分析多份数据",
    description: "提取订单与退款等多份业务表，按主键关联定位异常",
    prompt: "请分别提取订单表和退款表数据，按订单号关联计算已匹配净额，并将未匹配记录单列待核对。",
  },
  {
    icon: CalendarClock,
    iconAccent: "group-hover:border-amber-500/30 group-hover:bg-amber-500/10 group-hover:text-amber-600 dark:group-hover:text-amber-400",
    title: "研发与工作日报",
    description: "梳理关键进展与待办，生成结构化日报或周期任务",
    prompt: "我想整理一份工作或研发日报，请先问我今天的关键进展和待办事项，再帮我生成结构化日报。",
  },
];

function timeGreeting(): string {
  const hour = new Date().getHours();
  if (hour < 6) return "夜深了";
  if (hour < 12) return "上午好";
  if (hour < 14) return "中午好";
  if (hour < 18) return "下午好";
  return "晚上好";
}

export function ConversationWelcome({
  children,
  onSelect,
}: {
  children?: ReactNode;
  onSelect: (prompt: string) => void;
}) {
  return (
    <div className="relative mx-auto flex min-h-full w-full max-w-[740px] flex-col items-center justify-center px-4 py-8 text-center animate-in fade-in slide-in-from-bottom-2 duration-300 sm:px-6 sm:py-12">
      <div className="relative mb-4 flex flex-col items-center gap-3">
        <div className="relative flex items-center justify-center">
          <span
            aria-hidden="true"
            className="pointer-events-none absolute -inset-6 rounded-full bg-primary/12 blur-2xl dark:bg-primary/18"
          />
          <AgentMark className="relative size-11 rounded-[13px] [&_svg]:size-5.5" />
        </div>
        <span className="inline-flex items-center gap-1.5 rounded-full border border-border/80 bg-muted/50 px-3 py-0.5 text-[11px] font-medium text-muted-foreground shadow-2xs">
          <span aria-hidden="true" className="size-1.5 rounded-full bg-emerald-500" />
          {timeGreeting()} · Harness Agent 已就绪
        </span>
      </div>

      <h2 className="text-[23px] font-semibold tracking-[-0.028em] text-foreground sm:text-[28px]">
        开始一个真实任务
      </h2>
      <p className="mt-1.5 max-w-md text-[13px] leading-relaxed text-muted-foreground sm:text-[13.5px]">
        直接描述你的目标，或点选下方常用场景快速起草
      </p>

      {children ? <div className="mt-6 w-full">{children}</div> : null}

      <div
        aria-label="对话灵感"
        className="mt-4 grid w-full grid-cols-1 gap-2.5 text-left sm:grid-cols-2"
      >
        {welcomeSuggestions.map((item) => {
          const Icon = item.icon;
          return (
            <button
              className="welcome-card group flex items-start gap-3 rounded-2xl px-4 py-3.5 text-left active:scale-[0.99] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              key={item.title}
              onClick={() => onSelect(item.prompt)}
              type="button"
            >
              <span
                aria-hidden="true"
                className={cn(
                  "mt-0.5 grid size-8.5 shrink-0 place-items-center rounded-xl border border-border/80 bg-background/85 text-muted-foreground shadow-2xs transition-colors duration-150",
                  item.iconAccent,
                )}
              >
                <Icon className="size-4" />
              </span>
              <span className="min-w-0 flex-1">
                <span className="flex items-center justify-between gap-2">
                  <strong className="truncate text-[13px] font-semibold tracking-[-0.01em] text-foreground transition-colors group-hover:text-primary">
                    {item.title}
                  </strong>
                  <ArrowUpRight
                    aria-hidden="true"
                    className="size-3.5 shrink-0 -translate-x-0.5 text-muted-foreground/50 opacity-0 transition-all duration-150 group-hover:translate-x-0 group-hover:text-primary group-hover:opacity-100"
                  />
                </span>
                <span className="mt-0.5 block text-[12px] leading-relaxed text-muted-foreground">
                  {item.description}
                </span>
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
