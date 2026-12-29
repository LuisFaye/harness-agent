import {
  Blocks,
  CalendarClock,
  ChartNoAxesCombined,
  ChevronRight,
  MessageSquare,
  MoreHorizontal,
  Settings,
  Share2,
  UsersRound,
} from "lucide-react";
import { useState } from "react";
import { NavLink, useLocation } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useAuth } from "@/features/auth/auth-provider";
import { cn } from "@/lib/utils";

const topTabs = [
  { to: "/agent", label: "智能工作台", shortLabel: "工作台", icon: MessageSquare, owner: false },
  { to: "/runs", label: "运行监控", shortLabel: "监控", icon: ChartNoAxesCombined, owner: false },
  { to: "/capabilities", label: "能力中心", shortLabel: "能力", icon: Blocks, owner: true },
];

const secondaryNavigation = [
  { to: "/schedules", label: "自动任务", icon: CalendarClock, owner: true },
];

const moreNavigation = [
  { to: "/shared", label: "共享给我", description: "浏览伙伴分享的会话", icon: Share2, owner: false },
  { to: "/settings", label: "模型与设置", description: "模型连接与运行偏好", icon: Settings, owner: true },
  { to: "/members", label: "成员与邀请码", description: "管理工作空间成员", icon: UsersRound, owner: true },
];

/** BoardUI 风格侧栏顶部三段胶囊分区切换（激活项显示图标+文字，其余纯图标） */
export function AppTopTabs({
  collapsed = false,
  onNavigate,
}: {
  collapsed?: boolean;
  onNavigate?: () => void;
}) {
  const { user } = useAuth();
  const visibleTabs = topTabs.filter((item) => !item.owner || user?.is_owner);

  return (
    <div className="shrink-0 px-1 pt-0.5 pb-1.5">
      <div
        aria-label="工作区模块"
        className={cn(
          "shell-top-tabs",
          collapsed ? "flex-col items-stretch" : "flex items-center",
        )}
      >
        {visibleTabs.map(({ to, label, shortLabel, icon: Icon }) => (
          <NavLink
            aria-label={label}
            className={({ isActive }) => cn("shell-top-tab", isActive && "is-active")}
            key={to}
            onClick={onNavigate}
            title={label}
            to={to}
          >
            {({ isActive }) => (
              <>
                <Icon aria-hidden="true" />
                {isActive && !collapsed ? <span>{shortLabel}</span> : null}
              </>
            )}
          </NavLink>
        ))}
      </div>
    </div>
  );
}

export function AppNavigation({
  collapsed = false,
  onNavigate,
}: {
  collapsed?: boolean;
  onNavigate?: () => void;
}) {
  const { user } = useAuth();
  const { pathname } = useLocation();
  const [open, setOpen] = useState(false);
  const directItems = secondaryNavigation.filter((item) => !item.owner || user?.is_owner);
  const items = moreNavigation.filter((item) => !item.owner || user?.is_owner);
  const activeMoreItem = items.find((item) => pathname === item.to || pathname.startsWith(`${item.to}/`));
  const navigate = () => { setOpen(false); onNavigate?.(); };

  return (
    <nav aria-label="主要功能" className="shell-navigation flex shrink-0 flex-col">
      {directItems.map(({ to, label, icon: Icon }) => (
        <NavLink
          key={to}
          to={to}
          title={label}
          aria-label={label}
          onClick={navigate}
          className={({ isActive }) => cn("shell-navigation-link", isActive && "is-active")}
        >
          <Icon aria-hidden="true" />
          <span>{label}</span>
        </NavLink>
      ))}
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger render={<Button variant="ghost" className={cn("shell-navigation-link shell-more-trigger", activeMoreItem && "is-active")} aria-label="更多功能" title="更多功能" />}>
          <MoreHorizontal aria-hidden="true" />
          <span>更多与设置</span>
          <ChevronRight aria-hidden="true" className="shell-more-chevron ml-auto size-3.5 opacity-60" />
        </PopoverTrigger>
        <PopoverContent
          align="start"
          className="shell-more-popover w-60 max-w-[calc(100vw-2rem)] p-1.5"
          side={collapsed ? "right" : "bottom"}
          sideOffset={collapsed ? 10 : 4}
        >
          <p className="px-2.5 pb-1 pt-1 text-[10.5px] font-medium tracking-wider text-muted-foreground uppercase">空间与设置</p>
          <nav aria-label="更多功能" className="space-y-0.5">
            {items.map(({ to, label, description, icon: Icon }) => (
              <NavLink key={to} to={to} onClick={navigate} className={({ isActive }) => cn(
                "group/more flex items-center gap-2.5 rounded-xl px-2 py-1.5 transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                isActive && "bg-muted text-foreground",
              )}>
                <span className="grid size-7 shrink-0 place-items-center rounded-lg border border-border bg-card text-muted-foreground transition-colors group-hover/more:text-foreground">
                  <Icon aria-hidden="true" className="size-3.5 shrink-0" />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block text-[12.5px] font-medium leading-snug text-foreground">{label}</span>
                  <span className="block truncate text-[11px] text-muted-foreground">{description}</span>
                </span>
              </NavLink>
            ))}
          </nav>
        </PopoverContent>
      </Popover>
    </nav>
  );
}
