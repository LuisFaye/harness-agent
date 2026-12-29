import {
  ChevronsUpDown,
  History,
  LogOut,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Settings,
  Share2,
  UserRound,
  UsersRound,
} from "lucide-react";
import { useEffect, useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";

import { AgentMark } from "@/components/layout/agent-mark";
import { AppNavigation, AppTopTabs } from "@/components/layout/app-navigation";
import { AppearancePopover } from "@/components/layout/appearance-popover";
import { SidebarSessionSlotsProvider } from "@/components/layout/sidebar-session-slot";
import { ThemeToggle } from "@/components/layout/theme-toggle";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { createSessionId } from "@/features/agent/session-id";
import { useAuth } from "@/features/auth/auth-provider";
import { cn } from "@/lib/utils";

const SIDEBAR_WIDTH_CLASS = "w-[260px]";

export function AppShell() {
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => {
    try { return window.localStorage.getItem("sb-agent-sidebar-collapsed") === "true"; }
    catch { return false; }
  });
  const [mobileNavigationOpen, setMobileNavigationOpen] = useState(false);
  const [collapsedSessionsOpen, setCollapsedSessionsOpen] = useState(false);
  const [desktopSessionSlot, setDesktopSessionSlot] = useState<HTMLDivElement | null>(null);
  const [mobileSessionSlot, setMobileSessionSlot] = useState<HTMLDivElement | null>(null);
  const [collapsedSessionSlot, setCollapsedSessionSlot] = useState<HTMLDivElement | null>(null);
  const location = useLocation();
  const isAgentRoute = location.pathname === "/agent"
    || location.pathname.startsWith("/agent/");
  const isWorkspaceRoute = isAgentRoute
    || location.pathname === "/runs"
    || location.pathname.startsWith("/runs/");

  useEffect(() => {
    try { window.localStorage.setItem("sb-agent-sidebar-collapsed", String(sidebarCollapsed)); }
    catch { /* 偏好持久化不可用时保留本次页面状态。 */ }
  }, [sidebarCollapsed]);

  // 全局桌面端快捷键：⌘/Ctrl+B 切换侧栏收起与展开
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && !event.shiftKey && !event.altKey && event.key.toLowerCase() === "b") {
        const target = event.target as HTMLElement | null;
        if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)) {
          return;
        }
        event.preventDefault();
        setSidebarCollapsed((value) => !value);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  useEffect(() => {
    setMobileNavigationOpen(false);
    setCollapsedSessionsOpen(false);
  }, [location.pathname]);

  return (
    <SidebarSessionSlotsProvider
      value={{
        desktop: desktopSessionSlot,
        mobile: mobileSessionSlot,
        collapsed: collapsedSessionSlot,
      }}
    >
      <div className="app-frame flex h-dvh min-h-0 flex-col overflow-hidden bg-(--shell-canvas)">
        <a className="skip-link" href="#workspace-main">跳到主要内容</a>

        <header className={cn("z-30 flex shrink-0 items-center lg:hidden", isAgentRoute
          ? "absolute left-3 top-2.5"
          : "border-b border-border bg-(--chat-island) h-12 justify-between px-3")}>
          <Dialog open={mobileNavigationOpen} onOpenChange={setMobileNavigationOpen}>
            <DialogTrigger
              render={
                <Button
                  aria-label="打开工作台导航"
                  className={cn(
                    isAgentRoute
                      ? "size-8.5 rounded-full border border-border/80 bg-card shadow-xs hover:bg-card/90"
                      : "size-8.5",
                  )}
                  size="icon-sm"
                  variant="ghost"
                />
              }
            >
              <Menu aria-hidden="true" className="size-4" />
            </DialogTrigger>
            <DialogContent
              className="top-2 left-2 flex h-[calc(100dvh-16px)] max-h-[calc(100dvh-16px)] max-w-[17.5rem] translate-x-0 translate-y-0 flex-col content-start gap-0 rounded-3xl border border-border bg-sidebar p-1.5 shadow-2xl sm:max-w-[17.5rem]"
            >
              <DialogHeader className="sr-only">
                <DialogTitle>工作台导航</DialogTitle>
                <DialogDescription>切换功能或打开历史会话</DialogDescription>
              </DialogHeader>
              <AppTopTabs onNavigate={() => setMobileNavigationOpen(false)} />
              <NewConversationRow onNavigate={() => setMobileNavigationOpen(false)} />
              <AppNavigation onNavigate={() => setMobileNavigationOpen(false)} />
              <div className="min-h-32 flex-1 overflow-hidden" ref={setMobileSessionSlot} />
              <ShellStatus onNavigate={() => setMobileNavigationOpen(false)} />
            </DialogContent>
          </Dialog>
          {!isAgentRoute ? <>
            <div className="flex items-center gap-2">
              <AgentMark className="size-6" />
              <span className="text-[13.5px] font-semibold tracking-tight">Harness Agent</span>
            </div>
            <ThemeToggle />
          </> : null}
        </header>

        {/* BoardUI 悬浮圆角岛三栏容器：p-3 gap-4 */}
        <div className="liquid-glass-window flex min-h-0 flex-1 overflow-hidden lg:gap-4 lg:p-3">
          <aside className={cn(
            "shell-sidebar-island hidden shrink-0 flex-col overflow-x-hidden overflow-y-auto transition-[width] duration-300 ease-in-out lg:flex lg:rounded-3xl lg:border lg:p-[5px]",
            sidebarCollapsed ? "shell-sidebar-collapsed w-[60px]" : SIDEBAR_WIDTH_CLASS,
          )}
          >
            <AppTopTabs collapsed={sidebarCollapsed} />
            <NewConversationRow
              collapsed={sidebarCollapsed}
              onToggleCollapse={() => setSidebarCollapsed((value) => !value)}
            />
            <AppNavigation collapsed={sidebarCollapsed} />
            {sidebarCollapsed && isAgentRoute ? (
              <div className="mt-1 flex shrink-0 justify-center px-1">
                <Popover open={collapsedSessionsOpen} onOpenChange={setCollapsedSessionsOpen}>
                  <PopoverTrigger
                    render={
                      <Button
                        aria-label="打开最近对话"
                        className="shell-navigation-link w-full justify-center px-0"
                        title="最近对话"
                        variant="ghost"
                      />
                    }
                  >
                    <History aria-hidden="true" />
                  </PopoverTrigger>
                  <PopoverContent
                    align="start"
                    className="shell-more-popover flex h-[min(460px,calc(100dvh-6rem))] w-68 flex-col overflow-hidden p-1.5"
                    side="right"
                    sideOffset={10}
                  >
                    <div className="min-h-0 flex-1 overflow-hidden" ref={setCollapsedSessionSlot} />
                  </PopoverContent>
                </Popover>
              </div>
            ) : null}
            <div className={cn("flex-1 overflow-hidden", sidebarCollapsed ? "min-h-3" : isAgentRoute && "min-h-32")} ref={setDesktopSessionSlot} />
            <ShellStatus collapsed={sidebarCollapsed} />
          </aside>

          <main
            className={cn(
              "min-h-0 min-w-0 flex-1",
              isAgentRoute
                ? "flex flex-col overflow-hidden bg-transparent"
                : isWorkspaceRoute
                  ? "workspace-stage flex flex-col overflow-hidden bg-card lg:rounded-3xl lg:border lg:border-border"
                  : "workspace-stage management-workspace overflow-y-auto overscroll-contain bg-card px-4 py-5 sm:px-6 lg:rounded-3xl lg:border lg:border-border lg:px-8 lg:py-7",
            )}
            id="workspace-main"
            tabIndex={-1}
          >
            <Outlet />
          </main>
        </div>
      </div>
    </SidebarSessionSlotsProvider>
  );
}

function NewConversationRow({
  collapsed = false,
  onNavigate,
  onToggleCollapse,
}: {
  collapsed?: boolean;
  onNavigate?: () => void;
  onToggleCollapse?: () => void;
}) {
  const navigate = useNavigate();
  return (
    <div className={cn(
      "mt-1.5 flex shrink-0 items-center gap-1 px-1.5",
      collapsed && "flex-col gap-1.5 px-1",
    )}
    >
      <Button
        aria-label="新建对话"
        title="新建任务"
        className={cn(
          "shell-new-conversation",
          collapsed
            ? "h-8.5 w-full flex-none justify-center gap-0 px-0"
            : "min-w-0 flex-1 justify-start gap-2.5 px-2.5",
        )}
        onClick={() => {
          navigate(`/agent/${encodeURIComponent(createSessionId())}`);
          onNavigate?.();
        }}
        variant="ghost"
      >
        <Plus aria-hidden="true" className="size-4 stroke-[2]" />
        <span>新建任务</span>
      </Button>
      {onToggleCollapse ? (
        <Button
          aria-label={collapsed ? "展开侧栏" : "收起侧栏"}
          aria-expanded={!collapsed}
          className={cn(
            "shrink-0 rounded-xl text-muted-foreground hover:text-foreground",
            collapsed ? "h-8.5 w-full" : "size-8",
          )}
          onClick={onToggleCollapse}
          size="icon-sm"
          title={collapsed ? "展开侧栏 (⌘B)" : "收起侧栏 (⌘B)"}
          variant="ghost"
        >
          {collapsed ? <PanelLeftOpen aria-hidden="true" className="size-4" /> : <PanelLeftClose aria-hidden="true" className="size-4" />}
        </Button>
      ) : null}
    </div>
  );
}

function ShellStatus({
  collapsed = false,
  onNavigate,
}: {
  collapsed?: boolean;
  onNavigate?: () => void;
}) {
  const { logout, user } = useAuth();
  const [menuOpen, setMenuOpen] = useState(false);
  const initial = (user?.display_name || user?.email || "U").trim().slice(0, 1).toUpperCase();

  return (
    <div className="shell-account flex shrink-0 items-center justify-between gap-1.5 px-1 pt-2 pb-0.5">
      <Popover onOpenChange={setMenuOpen} open={menuOpen}>
        <PopoverTrigger
          render={
            <button
              aria-label="账号与空间菜单"
              className={cn(
                "shell-account-card flex items-center text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                collapsed
                  ? "size-9 flex-none justify-center rounded-full p-0"
                  : "min-w-0 flex-1 gap-2.5 rounded-[18px] px-2 py-1.5",
              )}
              type="button"
            />
          }
        >
          <span
            aria-hidden="true"
            className="grid size-7.5 shrink-0 place-items-center rounded-full text-[11px] font-semibold text-(--accent-cta-fg) shadow-xs"
            style={{
              backgroundImage:
                "linear-gradient(180deg, color-mix(in srgb, var(--accent-cta) 84%, white 16%) 0%, var(--accent-cta) 100%)",
            }}
          >
            {initial || <UserRound className="size-3.5" strokeWidth={1.8} />}
          </span>
          <span className="shell-account-profile-text min-w-0 flex-1 text-xs">
            <strong className="block truncate text-[12.5px] font-semibold leading-tight text-foreground">
              {user?.display_name || "用户"}
            </strong>
            <span className="block truncate text-[11px] text-muted-foreground">{user?.email}</span>
          </span>
          <ChevronsUpDown aria-hidden="true" className="shell-account-profile-chevron size-3.5 shrink-0 text-muted-foreground/75" />
        </PopoverTrigger>
        <PopoverContent
          align={collapsed ? "end" : "start"}
          className="liquid-glass w-60 rounded-2xl p-1.5"
          side={collapsed ? "right" : "top"}
          sideOffset={collapsed ? 10 : 8}
        >
          <div className="flex items-center gap-2.5 border-b border-border px-2.5 py-2">
            <AgentMark className="size-7 rounded-lg" />
            <div className="min-w-0">
              <p className="truncate text-xs font-semibold text-foreground">{user?.display_name || "用户"}</p>
              <p className="truncate text-[11px] text-muted-foreground">{user?.email}</p>
            </div>
          </div>
          <div className="space-y-0.5 py-1">
            <NavLink
              className="flex items-center gap-2.5 rounded-xl px-2.5 py-1.5 text-xs font-medium text-foreground/85 transition-colors hover:bg-muted hover:text-foreground"
              onClick={() => { setMenuOpen(false); onNavigate?.(); }}
              to="/shared"
            >
              <Share2 aria-hidden="true" className="size-3.5 text-muted-foreground" />
              共享给我
            </NavLink>
            {user?.is_owner ? (
              <>
                <NavLink
                  className="flex items-center gap-2.5 rounded-xl px-2.5 py-1.5 text-xs font-medium text-foreground/85 transition-colors hover:bg-muted hover:text-foreground"
                  onClick={() => { setMenuOpen(false); onNavigate?.(); }}
                  to="/settings"
                >
                  <Settings aria-hidden="true" className="size-3.5 text-muted-foreground" />
                  模型与设置
                </NavLink>
                <NavLink
                  className="flex items-center gap-2.5 rounded-xl px-2.5 py-1.5 text-xs font-medium text-foreground/85 transition-colors hover:bg-muted hover:text-foreground"
                  onClick={() => { setMenuOpen(false); onNavigate?.(); }}
                  to="/members"
                >
                  <UsersRound aria-hidden="true" className="size-3.5 text-muted-foreground" />
                  成员与邀请码
                </NavLink>
              </>
            ) : null}
          </div>
          <div className="border-t border-border pt-1">
            <button
              className="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-1.5 text-xs font-medium text-destructive transition-colors hover:bg-destructive/8"
              onClick={() => { setMenuOpen(false); void logout(); }}
              type="button"
            >
              <LogOut aria-hidden="true" className="size-3.5" />
              退出登录
            </button>
          </div>
          <p className="px-2.5 pt-1.5 pb-0.5 text-[10px] text-(--text-tertiary)">
            Harness Agent · 智能协同工作台
          </p>
        </PopoverContent>
      </Popover>

      <span className="shell-account-actions flex items-center gap-0.5 text-muted-foreground">
        <AppearancePopover collapsed={collapsed} />
        <ThemeToggle />
      </span>
    </div>
  );
}
