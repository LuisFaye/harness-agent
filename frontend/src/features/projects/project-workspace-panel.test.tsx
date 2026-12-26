// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DeliverableVersionDrawer } from "@/features/artifacts/deliverable-version-drawer";
import { ProjectWorkspacePanel } from "./project-workspace-panel";

describe("Phase 4 Liquid Glass Project Workspace & Deliverable Version Drawer", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders project rules, searches versioned citations, and shows deliverable diff & rollback", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/projects")) {
        return new Response(
          JSON.stringify({
            items: [
              {
                project_id: "proj-a",
                owner_user_id: "alice",
                name: "项目甲",
                description: "USD 财务项目",
                rules: ["统一使用 USD 汇报"],
                allowed_tools: ["read_excel"],
                session_ids: [],
                documents: [
                  {
                    doc_id: "doc-1",
                    project_id: "proj-a",
                    title: "结算规则",
                    source: "rules.pdf",
                    version: 2,
                    parse_status: "ready",
                    authorized: true,
                    deleted: false,
                    updated_at: "2026-12-26T00:00:00+00:00",
                  },
                ],
                experience_memories: [
                  {
                    candidate_id: "exp-1",
                    project_id: "proj-a",
                    task_id: "task-1",
                    content: "月报需先核对万元单位",
                    applicability: "财务月报",
                    expiry_condition: "模板改版",
                    status: "pending_confirmation",
                  },
                ],
                updated_at: "2026-12-26T00:00:00+00:00",
              },
            ],
            total: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/projects/proj-a/search")) {
        return new Response(
          JSON.stringify({
            project_id: "proj-a",
            query: "结算",
            items: [
              {
                doc_id: "doc-1",
                title: "结算规则",
                source: "rules.pdf",
                version: 2,
                location: "第 1 页",
                snippet: "项目甲采用 USD 税前口径",
                score: 2.5,
              },
            ],
            total: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const onRollback = vi.fn();
    render(
      <QueryClientProvider client={qc}>
        <ProjectWorkspacePanel />
        <DeliverableVersionDrawer
          diff={{
            kind: "xlsx",
            from_version: 1,
            to_version: 2,
            layout_check: "unchecked",
            sheet_diffs: [{ sheet_name: "汇总", row_delta: 1, col_delta: 0, total_cell_changes: 2 }],
          }}
          onRollback={onRollback}
          title="monthly.xlsx"
          versions={[
            {
              version: 1,
              filename: "monthly.xlsx",
              run_id: "run-1",
              size_bytes: 1200,
              openable: "passed",
              content_check: "passed",
              layout_check: "unchecked",
              created_at: "2026-12-26T00:00:00+00:00",
            },
            {
              version: 2,
              filename: "monthly.xlsx",
              run_id: "run-2",
              size_bytes: 1500,
              note: "补充华北",
              openable: "passed",
              content_check: "passed",
              layout_check: "unchecked",
              created_at: "2026-12-26T01:00:00+00:00",
            },
          ]}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText(/统一使用 USD 汇报/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("检索项目资料"), { target: { value: "结算" } });
    fireEvent.click(screen.getByRole("button", { name: /检索定位/ }));
    expect(await screen.findByText(/v2 · 第 1 页/)).toBeInTheDocument();
    expect(screen.getByText(/行变化 \+1/)).toBeInTheDocument();
    expect(screen.getByText("未检查排版")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: /回退到此版/ })[0]!);
    expect(onRollback).toHaveBeenCalledWith(1);
  });
});
