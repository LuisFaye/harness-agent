// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ArtifactCard } from "@/features/artifacts/artifact-card";
import { AuthProvider, useAuth } from "@/features/auth/auth-provider";
import type { Artifact } from "@/lib/api/schemas";

import { AgentPage } from "./agent-page";

function AuthAgentPage() {
  const { user } = useAuth();
  if (!user) return null;
  return <AgentPage />;
}

describe("R15: AgentPage mounts TaskPlanPanel and ArtifactCard mounts DeliverableVersionDrawer", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("loads session task inside AgentPage, amends requirements, handles 409 conflict on cancelled confirmation, and opens version drawer with diff & rollback from ArtifactCard", async () => {
    let taskState = {
      task_id: "task-r15-1",
      user_id: "u1",
      session_id: "sess-r15",
      original_goal: "对比两期月报并输出 Excel",
      active_requirements: ["对比两期月报并输出 Excel"],
      plan_version: 1,
      plan_change_notes: [] as string[],
      status: "waiting_confirmation",
      budget: {
        max_tool_calls: 12,
        max_duration_seconds: 180,
        max_replans: 2,
        used_tool_calls: 3,
        used_replans: 0,
        used_tokens: 0,
      },
      steps: [
        {
          step_id: "read_reports",
          title: "读取两份月报",
          depends_on: [],
          status: "completed",
          acceptance_criteria: [],
          used_tool_calls: 2,
          evidence_refs: ["sha256:abc"],
          artifact_ids: [],
          output_summary: "已读取两份工作簿",
          error_message: null,
          updated_at: "2026-12-26T00:00:00Z",
        },
        {
          step_id: "emit_deliverable",
          title: "生成 Excel 与结论",
          depends_on: ["read_reports"],
          status: "failed",
          acceptance_criteria: [],
          used_tool_calls: 1,
          evidence_refs: [],
          artifact_ids: [],
          output_summary: "",
          error_message: "缺少差额列",
          updated_at: "2026-12-26T00:00:00Z",
        },
      ],
      instructions: [] as Array<Record<string, unknown>>,
      confirmations: [
        {
          confirmation_id: "cfm-1",
          step_id: "emit_deliverable",
          target: "send_report",
          args_hash: "h1",
          auth_scope: "user",
          summary: "确认外发月报",
          plan_version: 1,
          status: "pending",
          consumed_at: null,
          created_at: "2026-12-26T00:00:00Z",
        },
      ],
      blocker: "等待确认：确认外发月报",
      next_action: "确认后继续执行",
      updated_at: "2026-12-26T00:00:00Z",
    };

    const versionsState = [
      {
        version: 1,
        filename: "monthly_diff.xlsx",
        run_id: "run-1",
        size_bytes: 1024,
        note: "初版草稿",
        openable: "passed",
        content_check: "failed",
        layout_check: "unchecked",
        diagnostics: [],
        created_at: "2026-12-26T00:00:00Z",
      },
      {
        version: 2,
        filename: "monthly_diff.xlsx",
        run_id: "run-2",
        size_bytes: 1200,
        note: "修复缺列后复核通过",
        openable: "passed",
        content_check: "passed",
        layout_check: "unchecked",
        diagnostics: [],
        created_at: "2026-12-26T00:05:00Z",
      },
    ];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";

      if (url.includes("/auth/me")) {
        return new Response(
          JSON.stringify({
            user: {
              id: "u1",
              email: "u1@example.com",
              display_name: "U1",
              role: "member",
              status: "active",
              is_owner: false,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/tasks?session_id=")) {
        return new Response(JSON.stringify({ items: [taskState], total: 1 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/tasks/task-r15-1/instructions") && method === "POST") {
        const body = JSON.parse(String(init?.body ?? "{}"));
        taskState = {
          ...taskState,
          plan_version: taskState.plan_version + 1,
          active_requirements: [...taskState.active_requirements, body.content],
          plan_change_notes: [...taskState.plan_change_notes, `v2 追加要求：${body.content}`],
        };
        return new Response(JSON.stringify({ task: taskState }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/tasks/task-r15-1/confirmations/cfm-1") && method === "POST") {
        return new Response(
          JSON.stringify({ detail: { message: "任务已取消，原确认票据已作废" } }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/deliverables/deliv-sess-r15-task-r15-1/versions") && method === "GET") {
        return new Response(
          JSON.stringify({ deliverable_id: "deliv-sess-r15-task-r15-1", items: versionsState, total: versionsState.length }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/deliverables/deliv-sess-r15-task-r15-1/diff")) {
        return new Response(
          JSON.stringify({
            kind: "xlsx",
            from_version: 1,
            to_version: 2,
            layout_check: "unchecked",
            sheet_diffs: [{ sheet_name: "差额汇总", row_delta: 0, col_delta: 1, total_cell_changes: 4 }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/deliverables/deliv-sess-r15-task-r15-1/rollback") && method === "POST") {
        const v3 = {
          version: 3,
          filename: "monthly_diff.xlsx",
          run_id: "rollback-v1",
          size_bytes: 1024,
          note: "回退至版本 v1",
          rolled_back_from_version: 1,
          openable: "passed",
          content_check: "passed",
          layout_check: "unchecked",
          diagnostics: [],
          created_at: "2026-12-26T00:10:00Z",
        };
        versionsState.push(v3);
        return new Response(JSON.stringify({ version: v3 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/sessions")) {
        return new Response(
          JSON.stringify({ items: [], total: 0, limit: 20, offset: 0, messages: [], has_more: false }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/artifacts") || url.includes("/attachments") || url.includes("/runs/active")) {
        return new Response(JSON.stringify({ items: [], total: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <AuthProvider>
          <MemoryRouter initialEntries={["/agent/sess-r15"]}>
            <Routes>
              <Route element={<AuthAgentPage />} path="/agent/:sessionId" />
            </Routes>
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>,
    );

    // 1) AgentPage 自动加载并展示真实 TaskPlanPanel
    expect(await screen.findByText("对比两期月报并输出 Excel")).toBeInTheDocument();
    expect(screen.getByText("确认外发月报")).toBeInTheDocument();

    // 2) 通过真实表单补充要求“只算华东”
    fireEvent.change(screen.getByLabelText("向当前任务补充要求"), { target: { value: "只算华东" } });
    fireEvent.click(screen.getByRole("button", { name: "补充" }));
    expect(await screen.findByText(/v2 追加要求：只算华东/)).toBeInTheDocument();

    // 3) 点击过期确认按钮 -> 收到 409 后页面可见错误提示
    fireEvent.click(screen.getByRole("button", { name: "确认执行" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/409|作废|失败/);

    // 4) 从 ArtifactCard 点击“版本历史”打开 DeliverableVersionDrawer、看 diff 并执行回退生成 v3
    const artifact: Artifact = {
      deliverable_id: "deliv-sess-r15-task-r15-1",
      artifact_id: "art-1",
      user_id: "u1",
      session_id: "sess-r15",
      run_id: "run-2",
      filename: "monthly_diff.xlsx",
      suffix: ".xlsx",
      content_type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
      size: 1200,
      sha256: "abc",
      summary: "月报差额汇总表",
      source_kind: "workspace_snapshot",
      source_path: "outputs/monthly_diff.xlsx",
      download_url: "/artifacts/art-1/download",
      retained: false,
      created_at: "2026-12-26T00:05:00Z",
      expires_at: null,
    };
    render(
      <QueryClientProvider client={qc}>
        <ul>
          <ArtifactCard artifact={artifact} />
        </ul>
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "版本历史 monthly_diff.xlsx" }));
    expect(await screen.findByText(/修复缺列后复核通过/)).toBeInTheDocument();
    expect(await screen.findByText(/版本差异：v1 → v2/)).toBeInTheDocument();

    const rollbackBtns = screen.getAllByRole("button", { name: /回退到此版/ });
    fireEvent.click(rollbackBtns[0]!);
    await waitFor(() => {
      expect(screen.getByText("v3")).toBeInTheDocument();
    });
  });

  it("handles legacy backend /runtime/capabilities 404 fallback and opens MemberDetailDrawer for collaboration tasks", async () => {
    // 1) 旧版后端无 /runtime/capabilities -> 优雅回退基础聊天，禁用协作核对按钮
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/auth/me")) {
        return new Response(
          JSON.stringify({ authenticated: true, user: { id: "u1", email: "u1@test.local", display_name: "U1", role: "owner", status: "active", is_owner: true } }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/runtime/capabilities")) {
        return new Response("<html>Not Found</html>", { status: 404, headers: { "Content-Type": "text/html" } });
      }
      if (url.includes("/tasks")) {
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/sessions/sess-legacy")) {
        return new Response(JSON.stringify({ session_id: "sess-legacy", messages: [], summary: null, context_observation: null }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/sessions")) {
        return new Response(JSON.stringify({ items: [], total: 0, limit: 30, offset: 0 }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/runs") || url.includes("/attachments") || url.includes("/artifacts") || url.includes("/skills")) {
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
    });

    const qc1 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc1}>
        <AuthProvider>
          <MemoryRouter initialEntries={["/agent/sess-legacy"]}>
            <Routes>
              <Route element={<AuthAgentPage />} path="/agent/:sessionId" />
            </Routes>
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("服务版本需更新")).toBeInTheDocument();
    // 输入框不再暴露手动“协作核对/单智能体”切换按钮，由服务端按任务复杂度自动调度
    expect(screen.queryByRole("button", { name: "协作核对" })).not.toBeInTheDocument();

    cleanup();
    vi.restoreAllMocks();

    // 2) 新版后端协作可用 -> 展示成员卡并点击“查看依据”打开 MemberDetailDrawer
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/auth/me")) {
        return new Response(
          JSON.stringify({ authenticated: true, user: { id: "u1", email: "u1@test.local", display_name: "U1", role: "owner", status: "active", is_owner: true } }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/runtime/capabilities")) {
        return new Response(
          JSON.stringify({
            protocol_version: "2.0",
            status: "collaboration_ready",
            status_message: "协作可用",
            parallel_mode_default: "single_agent",
            max_parallel_readonly_members: 2,
            execution_modes: ["single", "workflow", "team_coordinate", "team_tasks"],
            allowed_execution_preferences: ["auto", "single", "team"],
            features: {
              team_collaboration: true,
              task_planning: true,
              auto_routing: true,
              parallel_readonly: true,
              agent_profiles: true,
              agent_profiles_manage: true,
              background_execution: false,
              durable_queue: false,
              scheduler: false,
            },
            disabled_reasons: {},
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/tasks/task-collab-1/members/mrun-c1")) {
        return new Response(
          JSON.stringify({
            member: {
              task_id: "task-collab-1",
              plan_version: 1,
              member_run_id: "mrun-c1",
              member_instance_id: "contract-reader",
              step_id: "s1",
              profile_id: "document",
              profile_revision: 1,
              role: "document",
              display_name: "合同核对员",
              attempt_no: 1,
              scope_summary: "合同.pdf（版本 v1）",
              bound_file_ids: ["f1"],
              state: "completed",
              tool_calls: [
                {
                  tool_call_id: "tc1",
                  tool_name: "attachment_read",
                  status: "completed",
                  summary: "合同.pdf 第 2 页（ev-01）",
                  evidence_refs: ["ev-01"],
                },
              ],
              findings: [{ item: "交付日", value: "6月15日", evidence_ref: "ev-01" }],
              evidence_refs: ["ev-01"],
              evidences: [
                {
                  evidence_id: "ev-01",
                  file_id: "f1",
                  file_version: "ver123",
                  filename: "合同.pdf",
                  locator: "第 2 页",
                  snippet: "Delivery June 15, Tax Amount 120 WAN",
                },
              ],
              missing: [],
              usage: null,
              model_id: "default",
              cancel_requested: false,
              can_cancel: false,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/tasks")) {
        return new Response(
          JSON.stringify({
            items: [
              {
                task_id: "task-collab-1",
                user_id: "u1",
                session_id: "sess-collab",
                original_goal: "分别核对合同和验收纪要差异",
                active_requirements: ["分别核对合同和验收纪要差异"],
                plan_version: 1,
                plan_change_notes: [],
                status: "completed",
                execution_kind: "team_coordinate",
                team_mode: "coordinate",
                route_reason: "两份待核对资料，启动原生 Agno Team 顺序协作",
                allowed_actions: ["inspect_member"],
                verified_step_count: 3,
                required_step_count: 3,
                budget: { max_tool_calls: 18, max_duration_seconds: 180, max_replans: 2, used_tool_calls: 4, used_replans: 0, used_tokens: 0 },
                steps: [],
                instructions: [],
                member_runs: [
                  {
                    member_run_id: "mrun-c1",
                    member_instance_id: "contract-reader",
                    step_id: "s1",
                    profile_id: "document",
                    profile_revision: 1,
                    role: "document",
                    display_name: "合同核对员",
                    attempt_no: 1,
                    scope_summary: "合同.pdf（版本 v1）",
                    bound_file_ids: ["f1"],
                    state: "completed",
                    tool_call_count: 2,
                    finding_count: 2,
                    evidence_refs: ["ev-01"],
                    missing: [],
                    cancel_requested: false,
                    plan_version: 1,
                    updated_at: "2026-12-26T10:00:00Z",
                  },
                ],
                updated_at: "2026-12-26T10:00:00Z",
              },
            ],
            total: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/sessions/sess-collab")) {
        return new Response(JSON.stringify({ session_id: "sess-collab", messages: [], summary: null, context_observation: null }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/sessions")) {
        return new Response(JSON.stringify({ items: [], total: 0, limit: 30, offset: 0 }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200, headers: { "Content-Type": "application/json" } });
    });

    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc2}>
        <AuthProvider>
          <MemoryRouter initialEntries={["/agent/sess-collab"]}>
            <Routes>
              <Route element={<AuthAgentPage />} path="/agent/:sessionId" />
            </Routes>
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("合同核对员")).toBeInTheDocument();
    // 正常协作就绪时不展示冗余顶栏提示与手动切换按钮
    expect(screen.queryByText("协作可用")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "协作核对" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "查看依据" }));
    expect(await screen.findByText("Delivery June 15, Tax Amount 120 WAN")).toBeInTheDocument();
  });
});
