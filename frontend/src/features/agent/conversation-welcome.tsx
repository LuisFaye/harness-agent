import { ArrowUpRight, CalendarDays, ChartColumn, Files, FolderCode } from "lucide-react";
import type { ReactNode } from "react";

import { AgentMark } from "@/components/layout/agent-mark";

const welcomeSuggestions = [
  {
    icon: Files,
    title: "核对材料",
    description: "对比合同与验收纪要差异",
    prompt: "分别核对合同和验收纪要，列出交付日期与金额的差异。每条结论标明文件和页码，不确定的地方单独列出。",
  },
  {
    icon: FolderCode,
    title: "审阅代码",
    description: "检查接口定义与配置一致性",
    prompt: "审阅已授权代码目录中的接口定义、调用端和配置样例，排查字段名不一致并标出文件路径与行号。",
  },
  {
    icon: ChartColumn,
    title: "分析数据",
    description: "关联订单与退款并定位异常",
    prompt: "请分别提取订单表和退款表数据，按订单号关联计算已匹配净额，并将未匹配记录单列待核对。",
  },
  {
    icon: CalendarDays,
    title: "撰写日报",
    description: "梳理今日进展与明日待办",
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
    <div className="conversation-welcome mx-auto my-auto w-full max-w-(--conversation-width) px-4 py-8 sm:px-6">
      <div className="animate-ui-enter mb-7 flex flex-col items-center text-center">
        <span className="mb-4 grid size-11 place-items-center rounded-2xl border border-border bg-muted/50 shadow-2xs">
          <AgentMark className="size-7 rounded-[7px]" />
        </span>
        <h2 className="text-[clamp(22px,3.2vw,28px)] font-semibold tracking-[-0.03em] text-foreground">
          {timeGreeting()}，今天想做点什么？
        </h2>
        <p className="mt-1.5 text-[13.5px] text-muted-foreground">
          输入任务目标，或从下方场景快速起草，支持附件解析与多智能体协作
        </p>
      </div>

      {children}

      <div
        aria-label="对话灵感"
        className="mt-5 grid grid-cols-2 gap-2.5 md:grid-cols-4"
        role="group"
      >
        {welcomeSuggestions.map(({ icon: Icon, ...item }, index) => (
          <button
            className="welcome-card animate-ui-enter group flex flex-col items-start rounded-xl p-3.5 text-left"
            key={item.title}
            onClick={() => onSelect(item.prompt)}
            style={{ animationDelay: `${60 + index * 45}ms` }}
            title="填入输入框，编辑后发送"
            type="button"
          >
            <span className="mb-2.5 flex w-full items-center justify-between">
              <span className="grid size-7.5 place-items-center rounded-lg border border-border bg-muted/60 text-foreground/80 transition-colors group-hover:border-input group-hover:bg-card group-hover:text-foreground">
                <Icon aria-hidden="true" className="size-4" />
              </span>
              <ArrowUpRight
                aria-hidden="true"
                className="size-3.5 text-muted-foreground/45 transition-all group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-foreground"
              />
            </span>
            <strong className="text-[13px] font-semibold tracking-tight text-foreground">{item.title}</strong>
            <span className="mt-0.5 line-clamp-2 text-[12px] leading-snug text-muted-foreground">{item.description}</span>
          </button>
        ))}
      </div>
    </div>
  );
}
