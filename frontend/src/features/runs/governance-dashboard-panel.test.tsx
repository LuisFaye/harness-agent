// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AuthProvider, useAuth } from "@/features/auth/auth-provider";

import { GovernanceDashboardPanel } from "./governance-dashboard-panel";
import { RunsPage } from "./runs-page";

function AuthenticatedRunsPage() {
  const { user } = useAuth();
  if (!user) return null;
  return <RunsPage />;
}

describe("GovernanceDashboardPanel (Phase 5 Liquid Glass Dashboard + R03)", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("displays completion rate, unknown cost, failure stage badges, and disabled isolation guard reason", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          scope: "all_users_admin",
          scope_description: "全部用户的全量任务记录",
          time_window: "all_time",
          truncated: false,
          total_tasks: 4,
          completed_tasks: 3,
          completion_rate: 0.75,
          total_tokens: 12500,
          tokens_status: "recorded",
          estimated_cost_usd: "unknown",
          status_breakdown: { completed: 3, failed: 1 },
          failure_stage_breakdown: { emit_deliverable: 1 },
          isolation: {
            shell_git_exposed: false,
            deployable: false,
            os_name: "Linux",
            isolation_backend: "none",
            reason: "Linux 部署尚未配置并通过真实隔离环境验证，已强制禁用受控 Shell/Git",
          },
          parallel_mode_default: "single_agent",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <GovernanceDashboardPanel />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("75%")).toBeInTheDocument();
    expect(screen.getByText(/费用未知 \(unknown\)/)).toBeInTheDocument();
    expect(screen.getByText("受控 Shell 已停用")).toBeInTheDocument();
    expect(screen.getByText("失败阶段 emit_deliverable: 1")).toBeInTheDocument();
  });

  it("R03: surfaces 500 error inside RunsPage with retry recovery and shows empty state when 0 tasks", async () => {
    let govCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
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
      if (url.includes("/governance/dashboard")) {
        govCalls += 1;
        if (govCalls === 1) {
          return new Response(JSON.stringify({ detail: "internal error" }), {
            status: 500,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response(
          JSON.stringify({
            scope: "current_user_only",
            scope_description: "当前用户的全部任务记录",
            time_window: "all_time",
            truncated: false,
            total_tasks: 0,
            completed_tasks: 0,
            completion_rate: 0,
            total_tokens: 0,
            tokens_status: "unknown",
            estimated_cost_usd: "unknown",
            status_breakdown: {},
            failure_stage_breakdown: {},
            isolation: {
              shell_git_exposed: false,
              deployable: false,
              os_name: "Linux",
              isolation_backend: "none",
              reason: "受控 Shell 已停用",
            },
            parallel_mode_default: "single_agent",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/runs")) {
        return new Response(
          JSON.stringify({ items: [], total: 0, limit: 20, offset: 0 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <AuthProvider>
          <MemoryRouter initialEntries={["/runs"]}>
            <Routes>
              <Route element={<AuthenticatedRunsPage />} path="/runs" />
            </Routes>
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>,
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("质量与费用治理看板加载失败");
    fireEvent.click(screen.getByRole("button", { name: /重试/ }));

    await waitFor(() => {
      expect(screen.getByText("当前范围暂无任务记录")).toBeInTheDocument();
    });
    expect(screen.getByText(/用量未知 \(unknown\)/)).toBeInTheDocument();
  });
});
