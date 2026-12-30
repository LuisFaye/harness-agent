// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { MessageUserAttachments } from "@/features/agent/message-user-attachments";
import { ArtifactCard } from "@/features/artifacts/artifact-card";
import type { Artifact, Attachment } from "@/lib/api/schemas";
import { MemoryManagementPanel } from "./memory-management-panel";

function renderWithQuery(ui: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("Phase 1.4 Frontend UI: Memory Management, Attachment Coverage & Artifact Validation", () => {
  it("记忆管理面板展示统计、来源消息、作用域徽章与不删历史原文提示", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          items: [
            {
              id: "mem-1",
              scope: "timed",
              kind: "preference",
              key: "response_language",
              value: "英文",
              memory_text: "response_language: 英文",
              source: "auto",
              source_message: "记住 3 天，用英文回答",
              paused: false,
              expired: false,
              status: "active",
              expires_at: "2026-12-29T10:00:00+00:00",
              created_at: "2026-12-26T10:00:00+00:00",
              updated_at: "2026-12-26T10:00:00+00:00",
            },
          ],
          summary: { total: 1, active: 1, paused: 0, timed: 1 },
          notice: "删除或暂停记忆仅停止后续对话注入，不会删除历史聊天原文。",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    renderWithQuery(<MemoryManagementPanel />);

    expect(await screen.findByText("response_language: 英文")).toBeInTheDocument();
    expect(screen.getByText(/记住 3 天，用英文回答/)).toBeInTheDocument();
    expect(screen.getByText(/不会删除历史聊天原文/)).toBeInTheDocument();

    // 点击“新增记忆”展开表单
    fireEvent.click(screen.getByRole("button", { name: /新增记忆/ }));
    expect(screen.getByPlaceholderText(/月报对比默认只统计/)).toBeInTheDocument();
  });

  it("附件卡片只显示部分读取、无可读正文和解析失败徽章", () => {
    const attachments: Attachment[] = [
      {
        id: "att0",
        filename: "image.png",
        content_type: "image/png",
        size: 2400,
        suffix: ".png",
        parse_status: "success",
        parse_message: "图片已上传；使用视觉模型时会直接识别内容。",
        coverage_status: "complete",
        created_at: "2026-12-26T10:00:00Z",
        text_preview: "",
        download_url: "/attachments/att0/download",
      },
      {
        id: "att1",
        filename: "many_sheets.xlsx",
        content_type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        size: 12000,
        suffix: ".xlsx",
        parse_status: "partial",
        parse_message: "已读取 20/21 个工作表；未读工作表：Sheet21。",
        coverage_status: "partial",
        created_at: "2026-12-26T10:00:00Z",
        text_preview: "",
        download_url: "/attachments/att1/download",
      },
      {
        id: "att2",
        filename: "blank.pdf",
        content_type: "application/pdf",
        size: 4000,
        suffix: ".pdf",
        parse_status: "no_readable_text",
        parse_message: "PDF 共 1 页，无可提取正文（空白页或扫描件）。",
        coverage_status: "no_readable_text",
        created_at: "2026-12-26T10:00:00Z",
        text_preview: "",
        download_url: "/attachments/att2/download",
      },
    ];

    render(<MessageUserAttachments attachments={attachments} />);

    expect(screen.getByText("image.png")).toBeInTheDocument();
    expect(screen.queryByText("完整")).not.toBeInTheDocument();
    expect(screen.getByText("部分读取")).toBeInTheDocument();
    expect(screen.getByText(/20\/21/)).toBeInTheDocument();
    expect(screen.getByText("无可读正文")).toBeInTheDocument();
  });

  it("产物卡片展示三态校验结果与失败诊断提示", () => {
    const artifact: Artifact = {
      artifact_id: "0123456789abcdef0123456789abcdef",
      user_id: "u1",
      session_id: "s1",
      run_id: "ask-1",
      filename: "monthly_diff.xlsx",
      suffix: ".xlsx",
      content_type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
      size: 20480,
      sha256: "a".repeat(64),
      summary: "华东区月报对比表",
      source_kind: "workspace_snapshot",
      source_path: "outputs/ask-1/monthly_diff.xlsx",
      created_at: "2026-12-26T10:00:00Z",
      retained: false,
      expires_at: "2027-01-25T10:00:00Z",
      download_url: "/artifacts/0123456789abcdef0123456789abcdef/download",
      validation: {
        openable: "passed",
        content_check: "failed",
        layout_check: "unchecked",
        overall_status: "failed",
        diagnostics: ["缺少必需表头列：差额"],
      },
    };

    render(<ul><ArtifactCard artifact={artifact} /></ul>);

    expect(screen.getByText("可正常打开")).toBeInTheDocument();
    expect(screen.getByText("内容异常")).toBeInTheDocument();
    expect(screen.getByText("未检查排版")).toBeInTheDocument();
    expect(screen.getByText("缺少必需表头列：差额")).toBeInTheDocument();
  });
});
