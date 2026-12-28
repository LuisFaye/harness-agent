// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AutomationHubPanel } from "./automation-hub-panel";

function renderWithQuery(ui: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

describe("AutomationHubPanel (Phase 3 Liquid Glass UI)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("supports natural-language 3-run preview, notification diff inspection, and 403 revoked artifact feedback", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";

      if (url.endsWith("/automations") && method === "GET") {
        return new Response(
          JSON.stringify({
            items: [
              {
                plan_id: "auto-1",
                user_id: "u1",
                name: "每周月报对比",
                template: { template_id: "monthly", name: "月报", goal: "对比两份月报" },
                rule: { kind: "weekly", timezone: "Asia/Shanghai", hour: 18, minute: 0, weekday: 4 },
                status: "enabled",
                notify_policy: "change_only",
                next_run_at_utc: "2026-12-25T10:00:00+00:00",
                last_result_summary: "华东区净增 +15%",
                deliveries: [],
                updated_at: "2026-12-26T00:00:00+00:00",
              },
            ],
            total: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/automations/preview") && method === "POST") {
        return new Response(
          JSON.stringify({
            prompt: "每周五 18 点对比两份月报",
            goal: "每周五 18 点对比两份月报",
            timezone: "Asia/Shanghai",
            rule: { kind: "weekly", timezone: "Asia/Shanghai", hour: 18, minute: 0, weekday: 4 },
            next_runs: [
              { utc: "2026-12-25T10:00:00+00:00", local: "2026-12-25T18:00:00+08:00", timezone: "Asia/Shanghai" },
              { utc: "2027-01-01T10:00:00+00:00", local: "2027-01-01T18:00:00+08:00", timezone: "Asia/Shanghai" },
              { utc: "2027-01-08T10:00:00+00:00", local: "2027-01-08T18:00:00+08:00", timezone: "Asia/Shanghai" },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/automations/notifications/ntf-1/artifact")) {
        return new Response(JSON.stringify({ detail: "产物访问权限已撤销，禁止打开" }), {
          status: 403,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/automations/notifications") && method === "GET") {
        return new Response(
          JSON.stringify({
            items: [
              {
                notification_id: "ntf-1",
                user_id: "u1",
                plan_id: "auto-1",
                plan_name: "每周月报对比",
                delivery_id: "dlv-1",
                task_id: "task-1",
                status: "completed",
                title: "计划「每周月报对比」已完成",
                summary: "华东区净增 +15%",
                diff_summary: "相较上次结果有更新",
                current_artifact_id: "art-week-3",
                previous_artifact_id: "art-week-2",
                read: false,
                created_at: "2026-12-26T00:00:00+00:00",
              },
            ],
            total: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
    });

    renderWithQuery(<AutomationHubPanel />);

    // 1) 渲染已有计划并触发自然语言预览
    expect(await screen.findByText("每周月报对比")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "上传后对比月报" }));
    expect(screen.getByLabelText("自然语言自动化需求")).toHaveValue("上传文件完成时自动触发两期月报差额对比，生成 Excel");
    expect(screen.getByLabelText("A 期工作簿")).toBeInTheDocument();
    expect(screen.getByLabelText("B 期工作簿")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("自然语言自动化需求"), {
      target: { value: "每周五 18 点对比两份月报" },
    });
    fireEvent.click(screen.getByRole("button", { name: /预览触发时间/ }));
    expect(await screen.findByText(/2026-12-25 18:00:00/)).toBeInTheDocument();
    expect(screen.getByText(/2027-01-08 18:00:00/)).toBeInTheDocument();

    // 2) 切换到通知中心，看到历史差异标签并验证撤权 403 提示
    fireEvent.click(screen.getByRole("tab", { name: /通知中心/ }));
    expect(await screen.findByText("相较上次结果有更新")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /本次产物/ }));
    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent("产物访问权限已撤销");
    });

    expect(fetchMock).toHaveBeenCalled();
  });
});
