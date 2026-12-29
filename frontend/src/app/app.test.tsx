// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";

import { cleanup, configure, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

configure({ asyncUtilTimeout: 4000 });

import { App } from "@/App";
import { readTextFixture } from "@/test/fixture-loader";

const matchMedia = vi.fn().mockImplementation((query: string) => ({
  matches: false,
  media: query,
  onchange: null,
  addEventListener: vi.fn(),
  removeEventListener: vi.fn(),
  addListener: vi.fn(),
  removeListener: vi.fn(),
  dispatchEvent: vi.fn(),
}));

describe("React 工作台基础壳层", () => {
  beforeEach(() => {
    window.history.pushState(null, "", "/agent");
    window.location.hash = "#/agent";
    window.localStorage.clear();
    document.documentElement.className = "";
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: matchMedia,
    });
    vi.stubGlobal("fetch", createApiFetchMock());
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("提供真实聊天工作区和明确的阶段状态", async () => {
    render(<App />);

    expect(await screen.findByRole("heading", { name: "新对话" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "跳到主要内容" })).toHaveAttribute(
      "href",
      "#workspace-main",
    );
    expect(await screen.findByRole("heading", { name: /今天想做点什么/ })).toBeInTheDocument();
    expect(screen.getByLabelText("发送给 Harness Agent")).toBeInTheDocument();
  });

  it("示例保留原草稿、支持切换，且不会自动发送或带入新会话", async () => {
    render(<App />);
    await screen.findByRole("group", { name: "对话灵感" });
    const composer = screen.getByLabelText<HTMLTextAreaElement>("发送给 Harness Agent");
    expect(screen.queryByRole("button", { name: "分享会话给成员" })).not.toBeInTheDocument();
    fireEvent.change(composer, { target: { value: "请用表格展示。" } });
    fireEvent.click(screen.getByRole("button", { name: /核对材料/ }));
    expect(composer.value).toMatch(/^请用表格展示。\n分别核对合同/);
    fireEvent.click(screen.getByRole("button", { name: /分析数据/ }));
    expect(composer.value).toMatch(/^请用表格展示。\n请分别提取订单表/);
    await waitFor(() => expect(composer).toHaveFocus());
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/ask/stream"))).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "新建对话" }));
    await waitFor(() => expect(screen.getByLabelText("发送给 Harness Agent")).toHaveValue(""));
    await screen.findByRole("group", { name: "对话灵感" });
    expect(screen.getByLabelText("发送给 Harness Agent")).toHaveValue("");
  });

  it("可以切换路由和主题", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("link", { name: "运行监控" }));
    expect(await screen.findByRole("heading", { name: "运行监控" })).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: "切换到深色主题" })[0]!);
    expect(document.documentElement).toHaveClass("dark");
    expect(window.localStorage.getItem("sb-agent-theme")).toBe("dark");
  });

  it("管理路由加载真实页面而不是占位内容", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("link", { name: "自动任务" }));
    expect(await screen.findByRole("heading", { name: "自动任务" })).toBeInTheDocument();
    expect(await screen.findByText("暂无自动任务")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "能力中心" }));
    expect(await screen.findByRole("heading", { name: "能力中心" })).toBeInTheDocument();
    expect(await screen.findByText("当前没有可注册的 Tool。")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "更多功能" }));
    fireEvent.click(await screen.findByRole("link", { name: /模型与设置/ }));
    expect(await screen.findByRole("heading", { name: "设置" })).toBeInTheDocument();
    expect(await screen.findByDisplayValue("fixture-model")).toBeInTheDocument();
  });

  it("发送消息后消费真实 NDJSON 契约并显示最终 Markdown", async () => {
    render(<App />);

    const composer = await screen.findByLabelText("发送给 Harness Agent");
    fireEvent.change(composer, { target: { value: "查询成都天气" } });
    fireEvent.keyDown(composer, { key: "Enter", code: "Enter" });

    expect(await screen.findByText(
      "成都当前 28°C。",
      {},
      { timeout: 3000 },
    )).toBeInTheDocument();
    await waitFor(() => {
      expect(composer).toBeEnabled();
    });
    expect(screen.queryByText(/工具调用 \d+ 次 · 上限 \d+ 次/)).not.toBeInTheDocument();
  });

  it("移动端导航抽屉关闭后把焦点还给触发按钮", async () => {
    render(<App />);
    const trigger = await screen.findByRole("button", { name: "打开工作台导航" });

    fireEvent.click(trigger);
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(trigger).toHaveFocus();
  });

  it("对话页把会话列表放在左侧栏", async () => {
    render(<App />);

    expect(await screen.findByRole("button", { name: "搜索会话" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "搜索会话" }));
    expect(screen.getByRole("searchbox", { name: "搜索会话" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "新建对话" })).toBeInTheDocument();
    expect(screen.getByText("最近对话")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "收起会话列表" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "打开会话列表" })).not.toBeInTheDocument();
  });

  it("收起桌面侧栏后改为单列定高图标布局，不保留纵向挤压的 flex-1", async () => {
    const { container } = render(<App />);

    const collapseButton = await screen.findByRole("button", { name: "收起侧栏" });
    fireEvent.click(collapseButton);

    const sidebar = container.querySelector("aside.shell-sidebar-island");
    expect(sidebar).toHaveClass("shell-sidebar-collapsed");
    expect(screen.getByRole("button", { name: "展开侧栏" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "打开最近对话" })).toBeInTheDocument();

    const topTabs = sidebar?.querySelector('[aria-label="工作区模块"]');
    expect(topTabs).toHaveClass("flex-col");

    const newConversationBtn = sidebar?.querySelector("button.shell-new-conversation");
    expect(newConversationBtn).toHaveClass("flex-none", "w-full");
    expect(newConversationBtn).not.toHaveClass("flex-1");

    const accountBtn = sidebar?.querySelector("button.shell-account-card");
    expect(accountBtn).toHaveClass("flex-none");
    expect(accountBtn).not.toHaveClass("flex-1");
  });
});

function createApiFetchMock() {
  let completed = false;
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/ask/stream")) {
      const requestPayload = init?.body
        ? JSON.parse(String(init.body)) as { session_id?: string }
        : {};
      completed = Boolean(requestPayload.session_id);
      return new Response(readTextFixture("stream-success.ndjson"), {
        status: 200,
        headers: {
          "Content-Type": "application/x-ndjson",
          "X-Run-Id": "ask-fixture-success",
        },
      });
    }
    if (url.endsWith("/auth/me")) {
      return jsonResponse({
        user: {
          id: "default",
          email: "admin@test.local",
          display_name: "Admin",
          role: "owner",
          status: "active",
          is_owner: true,
          created_at: null,
          last_login_at: null,
        },
      });
    }
    if (url.endsWith("/auth/setup-status")) {
      return jsonResponse({ setup_required: false });
    }
    if (url.includes("/sessions?")) {
      return jsonResponse({ items: [], total: 0, limit: 30, offset: 0 });
    }
    if (url.includes("/schedules?")) {
      return jsonResponse({ items: [] });
    }
    if (url.endsWith("/tools")) {
      return jsonResponse({ items: [], total: 0 });
    }
    if (url.endsWith("/skills")) {
      return jsonResponse({ items: [] });
    }
    if (url.endsWith("/mcp/servers")) {
      return jsonResponse([]);
    }
    if (url.endsWith("/settings/model/available")) {
      return jsonResponse({ status: "ok", models: ["fixture-model", "fixture-model-alt"], duration_ms: 12 });
    }
    if (url.endsWith("/settings/model")) {
      const values = {
        provider: "openai_compatible",
        model_id: "fixture-model",
        base_url: "https://example.test/v1",
        api_key_configured: true,
        agno_telemetry: false,
        thinking_enabled: true,
        reasoning_effort: "high",
        context_token_budget: 4000,
      };
      return jsonResponse({
        config_path: "/tmp/config.toml",
        config_exists: true,
        config: values,
        effective: values,
        env_overrides: {},
        redacted_config: {},
      });
    }
    if (url.includes("/attachments?")) {
      return jsonResponse({ items: [] });
    }
    if (url.includes("/runs?")) {
      return jsonResponse({ items: [], total: 0, limit: 1, offset: 0 });
    }
    if (url.includes("/sessions/")) {
      const sessionId = decodeURIComponent(url.split("/sessions/")[1]?.split("?")[0] ?? "session-test");
      return jsonResponse({
        session_id: sessionId,
        messages: completed
          ? [
            {
              id: 1,
              session_id: sessionId,
              role: "user",
              content: "查询成都天气",
              created_at: "2026-07-28T10:00:00+08:00",
              run_id: "ask-fixture-success",
            },
            {
              id: 2,
              session_id: sessionId,
              role: "assistant",
              content: "成都当前 28°C。",
              created_at: "2026-07-28T10:00:01+08:00",
              run_id: "ask-fixture-success",
            },
          ]
          : [],
        summary: null,
        context_observation: null,
      });
    }
    return jsonResponse({});
  });
}

function jsonResponse(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}
