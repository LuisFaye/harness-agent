// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  PreviewSidebar,
  PreviewSidebarProvider,
  usePreviewSidebar,
} from "@/components/preview";
import { AgentPage } from "@/features/agent/agent-page";
import { MessageUserAttachments } from "@/features/agent/message-user-attachments";
import { ArtifactCard } from "@/features/artifacts/artifact-card";
import { AuthProvider, useAuth } from "@/features/auth/auth-provider";
import type { Artifact, Attachment } from "@/lib/api/schemas";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function GlobalPreviewHost() {
  const { activeItem, closePreview } = usePreviewSidebar();
  return <PreviewSidebar item={activeItem} onClose={closePreview} variant="docked" />;
}

function AuthAgentPage() {
  const { user } = useAuth();
  if (!user) return null;
  return <AgentPage />;
}

const sampleMarkdownArtifact: Artifact = {
  artifact_id: "0123456789abcdef0123456789abcdef",
  user_id: "u1",
  session_id: "sess-preview",
  run_id: "run-1",
  filename: "元旦会理自驾行程表.md",
  suffix: ".md",
  content_type: "text/markdown",
  size: 6420,
  sha256: "a".repeat(64),
  summary: "成都出发三天两晚自驾行程",
  source_kind: "workspace_snapshot",
  source_path: "outputs/run-1/元旦会理自驾行程表.md",
  created_at: "2026-12-29T05:50:00Z",
  retained: false,
  expires_at: null,
  download_url: "/artifacts/0123456789abcdef0123456789abcdef/download",
};

const sampleImageAttachment: Attachment = {
  id: "att-img-1",
  filename: "route-map.png",
  content_type: "image/png",
  size: 24576,
  suffix: ".png",
  parse_status: "success",
  parse_message: "图片已就绪",
  coverage_status: "complete",
  created_at: "2026-12-29T05:45:00Z",
  text_preview: "",
  download_url: "/attachments/att-img-1/download",
};

describe("Unified PreviewSidebar", () => {
  it("opens artifact and attachment previews in the same sidebar instead of modal dialogs", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response("# 会理行程\n\n第一天：成都出发", {
        status: 200,
        headers: { "Content-Type": "text/markdown; charset=utf-8" },
      }),
    );

    render(
      <PreviewSidebarProvider>
        <div>
          <ul>
            <ArtifactCard artifact={sampleMarkdownArtifact} />
          </ul>
          <MessageUserAttachments attachments={[sampleImageAttachment]} />
          <GlobalPreviewHost />
        </div>
      </PreviewSidebarProvider>,
    );

    // 1) 点击产物预览 -> 打开统一侧边栏，不渲染 role="dialog" 弹窗
    fireEvent.click(screen.getAllByRole("button", { name: "预览 元旦会理自驾行程表.md" })[0]!);

    const sidebar = await screen.findByLabelText("文件预览：元旦会理自驾行程表.md");
    expect(sidebar).toBeInTheDocument();
    expect(sidebar.tagName).toBe("ASIDE");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(await screen.findByText("第一天：成都出发", {}, { timeout: 4000 })).toBeInTheDocument();

    // 切换 Markdown 源码视图
    fireEvent.click(screen.getByRole("button", { name: "源码" }));
    expect(screen.getByText(/# 会理行程/)).toBeInTheDocument();

    // 2) 点击用户图片附件 -> 在同一侧边栏内切换展示图片，同样无弹窗
    fireEvent.click(screen.getByRole("button", { name: "预览附件 route-map.png" }));
    expect(screen.getByLabelText("文件预览：route-map.png")).toBeInTheDocument();
    expect(screen.getByAltText("route-map.png")).toBeInTheDocument();
    expect(screen.queryByText("正在侧边栏中预览图片，可随时下载原图。")).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    // 3) 按 Escape 关闭侧边栏
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByLabelText("文件预览：route-map.png")).not.toBeInTheDocument();
    });
  }, 10000);

  it("integrates artifact preview into AgentPage right sidebar tabs without opening a dialog", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/auth/me")) {
        return new Response(
          JSON.stringify({
            authenticated: true,
            user: {
              id: "u1",
              email: "u1@test.local",
              display_name: "U1",
              role: "owner",
              status: "active",
              is_owner: true,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/artifacts/0123456789abcdef0123456789abcdef/download")) {
        return new Response("# 元旦会理自驾行程表\n\n晴到多云 6.5~19.6°C", {
          status: 200,
          headers: { "Content-Type": "text/markdown; charset=utf-8" },
        });
      }
      if (url.includes("/artifacts")) {
        return new Response(
          JSON.stringify({ items: [sampleMarkdownArtifact], total: 1, limit: 100, offset: 0 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/sessions/sess-preview")) {
        return new Response(
          JSON.stringify({
            session_id: "sess-preview",
            messages: [
              {
                id: 1,
                session_id: "sess-preview",
                role: "user",
                content: "给我一个可下载的表",
                created_at: "2026-12-29T05:50:00Z",
                run_id: "run-1",
              },
              {
                id: 2,
                session_id: "sess-preview",
                role: "assistant",
                content: "已生成行程表。",
                created_at: "2026-12-29T05:51:00Z",
                run_id: "run-1",
              },
            ],
            summary: null,
            context_observation: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/sessions")) {
        return new Response(
          JSON.stringify({ items: [], total: 0, limit: 30, offset: 0 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ items: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });

    render(
      <QueryClientProvider client={qc}>
        <AuthProvider>
          <PreviewSidebarProvider>
            <MemoryRouter initialEntries={["/agent/sess-preview"]}>
              <Routes>
                <Route element={<AuthAgentPage />} path="/agent/:sessionId" />
              </Routes>
            </MemoryRouter>
          </PreviewSidebarProvider>
        </AuthProvider>
      </QueryClientProvider>,
    );

    const previewButtons = await screen.findAllByRole("button", { name: "预览 元旦会理自驾行程表.md" });
    fireEvent.click(previewButtons[0]!);

    expect(await screen.findByLabelText("文件预览：元旦会理自驾行程表.md")).toBeInTheDocument();
    expect(await screen.findByText(/晴到多云/, {}, { timeout: 4000 })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    // 右侧边栏切换回“产物”页签
    fireEvent.click(screen.getByRole("tab", { name: /产物/ }));
    expect(screen.getByLabelText("会话产物")).toBeInTheDocument();

    // 在产物栏内再次点击同一产物，重新切回“预览”页签
    const allPreviewBtns = screen.getAllByRole("button", { name: "预览中" });
    fireEvent.click(allPreviewBtns[allPreviewBtns.length - 1]!);
    expect(await screen.findByLabelText("文件预览：元旦会理自驾行程表.md")).toBeInTheDocument();

    // 关闭右侧预览侧边栏
    fireEvent.click(screen.getByRole("button", { name: "关闭预览侧边栏" }));
    expect(screen.queryByLabelText("文件预览：元旦会理自驾行程表.md")).not.toBeInTheDocument();
  }, 10000);
});
