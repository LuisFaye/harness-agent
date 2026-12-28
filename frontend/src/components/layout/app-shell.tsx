import { History, LogOut, Menu, PanelLeftClose, PanelLeftOpen, Plus, UserRound } from "lucide-react";
import { useEffect, useState } from "react";
import { Outlet, useLocation, useNavigate } from "react-router-dom";

import { AgentMark } from "@/components/layout/agent-mark";
import { AppNavigation } from "@/components/layout/app-navigation";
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

const SIDEBAR_WIDTH_CLASS = "w-[236px]";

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
      <div className="app-frame flex h-dvh min-h-0 flex-col overflow-hidden bg-transparent lg:p-3">
        <a className="skip-link" href="#workspace-main">跳到主要内容</a>

        <header className={cn("z-30 flex shrink-0 items-center lg:hidden", isAgentRoute
          ? "absolute left-2 top-2"
          : "liquid-glass mx-2 mt-2 h-12 justify-between rounded-2xl px-3.5")}>
          <Dialog open={mobileNavigationOpen} onOpenChange={setMobileNavigationOpen}>
            <DialogTrigger
              render={
                <Button
                  aria-label="打开工作台导航"
                  size="icon-sm"
                  variant="ghost"
                />
              }
            >
              <Menu aria-hidden="true" />
            </DialogTrigger>
            <DialogContent
              className="liquid-glass top-2 left-2 flex h-[calc(100dvh-16px)] max-h-[calc(100dvh-16px)] max-w-[18.5rem] translate-x-0 translate-y-0 flex-col content-start rounded-[22px] p-0 sm:max-w-[18.5rem]"
            >
              <DialogHeader className="sr-only">
                <DialogTitle>工作台导航</DialogTitle>
                <DialogDescription>切换功能或打开历史会话</DialogDescription>
              </DialogHeader>
              <Brand />
              <NewConversationButton onNavigate={() => setMobileNavigationOpen(false)} />
              <AppNavigation onNavigate={() => setMobileNavigationOpen(false)} />
              <div className="min-h-0 flex-1 overflow-hidden" ref={setMobileSessionSlot} />
              <ShellStatus />
            </DialogContent>
          </Dialog>
          {!isAgentRoute ? <>
            <div className="flex items-center gap-2">
              <AgentMark className="size-7" />
              <span className="text-[13.5px] font-semibold tracking-tight">Harness <span className="font-normal text-muted-foreground">Agent</span></span>
            </div>
            <ThemeToggle />
          </> : null}
        </header>

        <div className="liquid-glass-window flex min-h-0 flex-1 overflow-hidden lg:rounded-[24px]">
          <aside className={cn(
            "hidden shrink-0 flex-col overflow-hidden bg-transparent transition-[width] duration-200 ease-out lg:flex",
            sidebarCollapsed ? "shell-sidebar-collapsed w-[68px]" : SIDEBAR_WIDTH_CLASS,
          )}
          >
            <div className="relative shrink-0">
              {!sidebarCollapsed ? (
                <Brand />
              ) : (
                <div className="flex flex-col items-center gap-1 pt-3 pb-1">
                  <AgentMark className="size-8 rounded-[9px]" />
                </div>
              )}
              <Button
                aria-label={sidebarCollapsed ? "展开侧栏" : "收起侧栏"}
                aria-expanded={!sidebarCollapsed}
                title={sidebarCollapsed ? "展开侧栏 (⌘B)" : "收起侧栏 (⌘B)"}
                className={sidebarCollapsed ? "mx-auto my-1.5 flex text-muted-foreground hover:text-foreground" : "absolute top-3 right-2.5 text-muted-foreground hover:text-foreground"}
                onClick={() => setSidebarCollapsed((value) => !value)}
                size="icon-sm"
                variant="ghost"
              >
                {sidebarCollapsed ? <PanelLeftOpen aria-hidden="true" /> : <PanelLeftClose aria-hidden="true" />}
              </Button>
            </div>
            <NewConversationButton onNavigate={() => setMobileNavigationOpen(false)} />
            <AppNavigation />
            {sidebarCollapsed && isAgentRoute ? (
              <div className="mt-1 flex justify-center px-2.5">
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
            <div className="min-h-0 flex-1 overflow-hidden" ref={setDesktopSessionSlot} />
            <ShellStatus />
          </aside>

          <main
            className={cn(
              "workspace-stage min-h-0 min-w-0 flex-1 bg-white/92 dark:bg-[#0d121c]/92 lg:my-2 lg:mr-2 lg:rounded-[18px] lg:border lg:border-border/80",
              isWorkspaceRoute
                ? "flex flex-col overflow-hidden"
                : "management-workspace overflow-y-auto overscroll-contain px-4 py-5 sm:px-6 lg:px-8 lg:py-7",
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

function Brand() {
  return (
    <div className="shell-brand flex shrink-0 items-center gap-2.5">
      <AgentMark />
      <div className="min-w-0">
        <strong className="block truncate text-[14.5px] font-semibold tracking-[-0.02em] text-foreground">
          Harness <span className="font-normal text-muted-foreground">Agent</span>
        </strong>
      </div>
    </div>
  );
}

function NewConversationButton({ onNavigate }: { onNavigate?: () => void }) {
  const navigate = useNavigate();
  return (
    <div className="shrink-0 px-2.5 pb-1.5">
      <Button
        aria-label="新建对话"
        title="新建对话"
        className="shell-new-conversation w-full gap-1.5 px-3"
        onClick={() => {
          navigate(`/agent/${encodeURIComponent(createSessionId())}`);
          onNavigate?.();
        }}
        variant="ghost"
      >
        <Plus aria-hidden="true" className="size-4 stroke-[2.1]" />
        <span>新建任务</span>
      </Button>
    </div>
  );
}

function ShellStatus() {
  const { logout, user } = useAuth();
  const initial = (user?.display_name || user?.email || "U").trim().slice(0, 1).toUpperCase();
  return (
    <div className="shell-account flex shrink-0 items-center justify-between gap-2 px-3 py-2.5">
      <span className="flex min-w-0 items-center gap-2.5">
        <span
          aria-hidden="true"
          className="grid size-7.5 shrink-0 place-items-center rounded-full border border-primary/20 bg-gradient-to-br from-primary/15 to-sky-400/10 text-[11.5px] font-semibold text-primary shadow-2xs"
        >
          {initial || <UserRound className="size-3.5" strokeWidth={1.8} />}
        </span>
        <span className="min-w-0 text-xs text-sidebar-foreground">
          <strong className="block truncate text-[12px] font-semibold leading-tight text-foreground">{user?.display_name || "用户"}</strong>
          <span className="block truncate text-[10.5px] text-muted-foreground">{user?.email}</span>
        </span>
      </span>
      <span className="flex items-center gap-0.5 text-muted-foreground">
        <ThemeToggle />
        <Button aria-label="退出登录" title="退出登录" onClick={() => void logout()} size="icon-sm" variant="ghost">
          <LogOut aria-hidden="true" className="size-3.5" />
        </Button>
      </span>
    </div>
  );
}
