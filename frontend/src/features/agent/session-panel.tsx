import { LoaderCircle, MessageSquarePlus, Search, SlidersHorizontal, Star, X } from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Sidebar,
  SidebarContent,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar";
import type { SessionSummary } from "@/lib/api/schemas";
import { cn } from "@/lib/utils";
import type { SessionTimeFilter } from "./session-time-filter";

interface SessionPanelProps {
  sessions: SessionSummary[];
  activeSessionId: string;
  timeFilter?: SessionTimeFilter;
  totalSessions?: number;
  loading: boolean;
  loadingMore: boolean;
  hasMore: boolean;
  keyword: string;
  error: unknown;
  onKeywordChange: (keyword: string) => void;
  onTimeFilterChange?: (filter: SessionTimeFilter) => void;
  onLoadMore: () => void;
  onSelect: (sessionId: string) => void;
  onNew?: () => void;
  onToggleFavorite?: (sessionId: string) => void;
  favoriteSessionIds?: string[];
  runningSessionIds?: string[];
  completedSessionIds?: string[];
  className?: string;
}

interface SessionGroup {
  label: string;
  items: SessionSummary[];
}

export function SessionPanel({
  sessions,
  activeSessionId,
  timeFilter = "all",
  totalSessions = 0,
  loading,
  loadingMore,
  hasMore,
  keyword,
  error,
  onKeywordChange,
  onTimeFilterChange = () => {},
  onLoadMore,
  onSelect,
  onNew,
  onToggleFavorite,
  favoriteSessionIds = [],
  runningSessionIds = [],
  completedSessionIds = [],
  className,
}: SessionPanelProps) {
  const [searchInput, setSearchInput] = useState(keyword);
  const [searchOpen, setSearchOpen] = useState(Boolean(keyword));
  const [filterOpen, setFilterOpen] = useState(false);
  const searchId = useId();
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const loadSentinelRef = useRef<HTMLDivElement | null>(null);

  const favoriteSet = useMemo(() => new Set(favoriteSessionIds), [favoriteSessionIds]);

  const sessionGroups = useMemo((): SessionGroup[] => {
    if (!sessions.length) return [];
    // 搜索中或只剩 1-2 条时直接平铺，避免过多空洞分组头
    if (keyword.trim() || sessions.length <= 2) {
      const sorted = favoriteSet.size
        ? [...sessions].sort((a, b) => (favoriteSet.has(a.session_id) ? 0 : 1) - (favoriteSet.has(b.session_id) ? 0 : 1))
        : sessions;
      return [{ label: "", items: sorted }];
    }

    const favorites: SessionSummary[] = [];
    const today: SessionSummary[] = [];
    const recent7d: SessionSummary[] = [];
    const earlier: SessionSummary[] = [];

    const now = new Date();
    const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const sevenDaysAgo = startOfToday - 6 * 24 * 60 * 60 * 1000;

    for (const session of sessions) {
      if (favoriteSet.has(session.session_id)) {
        favorites.push(session);
        continue;
      }
      const ts = session.last_message_at ? new Date(session.last_message_at).getTime() : NaN;
      if (!Number.isNaN(ts) && ts >= startOfToday) {
        today.push(session);
      } else if (!Number.isNaN(ts) && ts >= sevenDaysAgo) {
        recent7d.push(session);
      } else {
        earlier.push(session);
      }
    }

    const groups: SessionGroup[] = [];
    if (favorites.length) groups.push({ label: "已收藏", items: favorites });
    if (today.length) groups.push({ label: "今天", items: today });
    if (recent7d.length) groups.push({ label: "近 7 天", items: recent7d });
    if (earlier.length) groups.push({ label: "更早", items: earlier });
    return groups;
  }, [favoriteSet, keyword, sessions]);

  useEffect(() => {
    const timer = window.setTimeout(() => onKeywordChange(searchInput.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [onKeywordChange, searchInput]);

  // ⌘/Ctrl+K 快速打开并聚焦会话搜索
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && !event.shiftKey && !event.altKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setSearchOpen(true);
        window.requestAnimationFrame(() => searchInputRef.current?.focus());
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  useEffect(() => {
    const sentinel = loadSentinelRef.current;
    if (!sentinel || !hasMore || loadingMore || typeof IntersectionObserver === "undefined") {
      return;
    }
    const observer = new IntersectionObserver(([entry]) => {
      if (entry?.isIntersecting) {
        onLoadMore();
      }
    }, { rootMargin: "160px" });
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMore, loadingMore, onLoadMore]);

  return (
    <Sidebar
      aria-label="最近对话"
      className={`shell-session-panel ${className ?? ""}`}
      role="region"
    >
      <SidebarHeader>
        {onNew ? (
          <Button className="w-full justify-start" onClick={onNew}>
            <MessageSquarePlus aria-hidden="true" />
            新建对话
          </Button>
        ) : null}
        <div className="flex items-center justify-between gap-2">
          <h2 className="flex min-w-0 items-center gap-1.5 truncate pl-2 text-[11.5px] font-medium tracking-tight text-muted-foreground">
            <span>最近对话</span>
            <span className="font-mono text-[10.5px] text-muted-foreground/75 tabular-nums">
              {totalSessions}
            </span>
          </h2>
          <div className="flex items-center gap-0.5">
            <Button
              aria-label={searchOpen || keyword ? "关闭并清除会话搜索" : "搜索会话"}
              aria-expanded={searchOpen || Boolean(keyword)}
              title="搜索会话 (⌘K)"
              size="icon-xs"
              variant="ghost"
              className={searchOpen || keyword ? "bg-muted text-foreground" : "text-muted-foreground"}
              onClick={() => {
                if (searchOpen || keyword) {
                  setSearchInput("");
                  onKeywordChange("");
                  setSearchOpen(false);
                } else {
                  setSearchOpen(true);
                  window.requestAnimationFrame(() => searchInputRef.current?.focus());
                }
              }}
            >
              <Search aria-hidden="true" className="size-3.5" />
            </Button>
            <Popover open={filterOpen} onOpenChange={setFilterOpen}>
              <PopoverTrigger
                render={
                  <Button
                    aria-label="筛选会话"
                    title="筛选会话"
                    size="icon-xs"
                    variant="ghost"
                    className={timeFilter !== "all" ? "bg-muted text-foreground" : "text-muted-foreground"}
                  />
                }
              >
                <SlidersHorizontal aria-hidden="true" className="size-3.5" />
              </PopoverTrigger>
              <PopoverContent side="bottom" align="end" className="w-52 rounded-xl border-border p-2.5 shadow-lg">
                <p className="mb-2 px-1 text-[11px] font-medium text-muted-foreground">会话时间范围</p>
                <div aria-label="会话时间范围" className="grid grid-cols-2 gap-1" role="group">
                  {([["all", "全部"], ["today", "今天"], ["yesterday", "昨天"], ["7d", "7天内"]] as const).map(([value, label]) => (
                    <Button
                      key={value}
                      size="xs"
                      aria-pressed={timeFilter === value}
                      variant={timeFilter === value ? "secondary" : "ghost"}
                      onClick={() => {
                        onTimeFilterChange(value);
                        setFilterOpen(false);
                      }}
                    >
                      {label}
                    </Button>
                  ))}
                </div>
              </PopoverContent>
            </Popover>
          </div>
        </div>
        {timeFilter !== "all" ? (
          <button
            type="button"
            className="mx-1.5 flex min-h-6 items-center gap-1 self-start rounded-md border border-border bg-card px-2 py-0.5 text-[11px] font-medium text-foreground transition-colors hover:bg-muted"
            onClick={() => onTimeFilterChange("all")}
            aria-label="清除会话时间筛选"
          >
            {timeFilter === "today" ? "今天" : timeFilter === "yesterday" ? "昨天" : "7天内"}
            <X aria-hidden="true" className="size-3 text-muted-foreground" />
          </button>
        ) : null}
        {searchOpen || keyword ? (
          <div className="relative pt-0.5">
            <Search
              aria-hidden="true"
              className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
            />
            <input
              ref={searchInputRef}
              aria-label="搜索会话"
              autoFocus
              className="h-8 w-full rounded-lg border border-border bg-card pr-2.5 pl-8 text-xs text-foreground outline-none transition-colors placeholder:text-muted-foreground focus-visible:border-input focus-visible:ring-2 focus-visible:ring-ring/25"
              id={searchId}
              onChange={(event) => setSearchInput(event.target.value)}
              placeholder="搜索标题或内容…"
              type="search"
              value={searchInput}
            />
          </div>
        ) : null}
      </SidebarHeader>

      <SidebarContent>
        {loading ? <SessionSkeleton /> : null}
        {error ? (
          <p className="rounded-lg border border-destructive/20 bg-destructive/8 p-2.5 text-xs text-destructive" role="alert">
            会话列表加载失败，请稍后重试。
          </p>
        ) : null}
        {!loading && !error && sessions.length === 0 ? (
          <p className="px-3 py-8 text-center text-xs text-muted-foreground">
            {keyword ? "没有匹配的会话" : "还没有历史对话"}
          </p>
        ) : null}
        <div className="space-y-3">
          {sessionGroups.map((group) => (
            <div key={group.label || "all"}>
              {group.label ? (
                <p className="mb-1 px-2 text-[10.5px] font-medium text-muted-foreground/75">
                  {group.label}
                </p>
              ) : null}
              <SidebarMenu>
                {group.items.map((session) => {
                  const isFavorite = favoriteSet.has(session.session_id);
                  const isRunning = runningSessionIds.includes(session.session_id);
                  const isCompleted = completedSessionIds.includes(session.session_id);
                  return (
                    <SidebarMenuItem className="group/session relative" key={session.session_id}>
                      <SidebarMenuButton
                        title={session.title || "未命名对话"}
                        isActive={session.session_id === activeSessionId}
                        onClick={() => onSelect(session.session_id)}
                      >
                        <span className="flex w-full min-w-0 items-center justify-between gap-2 text-left">
                          <strong className="flex min-w-0 flex-1 items-center gap-1.5 truncate text-[12.5px] font-normal leading-snug">
                            {isFavorite ? (
                              <Star
                                aria-hidden="true"
                                className="size-3 shrink-0 fill-amber-500 text-amber-500"
                              />
                            ) : null}
                            <span className="truncate">{session.title || "未命名对话"}</span>
                            {isRunning ? (
                              <span className="inline-flex shrink-0 items-center">
                                <LoaderCircle
                                  aria-hidden="true"
                                  className="size-3 animate-spin text-primary motion-reduce:animate-none"
                                />
                                <span className="sr-only">Agent 正在处理</span>
                              </span>
                            ) : isCompleted ? (
                              <span className="inline-flex size-3 shrink-0 items-center justify-center">
                                <span
                                  aria-hidden="true"
                                  className="size-1.5 rounded-full bg-success ring-2 ring-success/20"
                                />
                                <span className="sr-only">Agent 已完成，尚未查看</span>
                              </span>
                            ) : null}
                            {isFavorite ? <span className="sr-only">本地收藏</span> : null}
                          </strong>
                          <time className={cn(
                            "shrink-0 rounded-[6px] bg-foreground/[0.055] px-1.5 py-0.5 text-[10.5px] font-medium text-muted-foreground tabular-nums transition-opacity duration-150 dark:bg-white/[0.07]",
                            onToggleFavorite && "group-hover/session:opacity-0",
                          )}>
                            {formatSessionTime(session.last_message_at)}
                          </time>
                        </span>
                      </SidebarMenuButton>
                      {onToggleFavorite ? (
                        <button
                          aria-label={isFavorite ? "取消收藏" : "收藏对话"}
                          className="absolute top-1/2 right-1.5 grid size-6 -translate-y-1/2 place-items-center rounded-md text-muted-foreground opacity-0 transition-opacity hover:bg-muted hover:text-foreground focus-visible:opacity-100 group-hover/session:opacity-100"
                          onClick={(event) => {
                            event.stopPropagation();
                            onToggleFavorite(session.session_id);
                          }}
                          title={isFavorite ? "取消收藏" : "收藏对话"}
                          type="button"
                        >
                          <Star className={cn("size-3", isFavorite && "fill-amber-500 text-amber-500")} />
                        </button>
                      ) : null}
                    </SidebarMenuItem>
                  );
                })}
              </SidebarMenu>
            </div>
          ))}
        </div>
        <div ref={loadSentinelRef} />
        {hasMore ? (
          <Button
            className="mt-2 w-full text-xs text-muted-foreground"
            disabled={loadingMore}
            onClick={onLoadMore}
            size="sm"
            variant="ghost"
          >
            {loadingMore ? "正在加载…" : "加载更多"}
          </Button>
        ) : null}
      </SidebarContent>
    </Sidebar>
  );
}

function formatSessionTime(value: string | null): string {
  if (!value) {
    return "暂无";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  const now = new Date();
  const diffMs = now.getTime() - date.getTime();
  if (diffMs >= 0) {
    const diffMinutes = Math.floor(diffMs / 60_000);
    if (diffMinutes < 2) {
      return "现在";
    }
    if (diffMinutes < 60) {
      return `${diffMinutes}m`;
    }
    const diffHours = Math.floor(diffMinutes / 60);
    if (diffHours < 24 && date.getDate() === now.getDate()) {
      return `${diffHours}h`;
    }
  }
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfYesterday = startOfToday - 24 * 60 * 60 * 1000;
  if (date.getTime() >= startOfYesterday && date.getTime() < startOfToday) {
    return "昨天";
  }
  if (date.getFullYear() === now.getFullYear()) {
    return new Intl.DateTimeFormat("zh-CN", {
      month: "2-digit",
      day: "2-digit",
    }).format(date);
  }
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

function SessionSkeleton() {
  return (
    <div aria-label="正在加载会话" className="space-y-1.5 p-1" role="status">
      {[0, 1, 2].map((item) => (
        <div className="h-8 animate-pulse rounded-lg bg-muted" key={item} />
      ))}
    </div>
  );
}
