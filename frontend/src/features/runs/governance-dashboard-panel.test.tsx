// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { GovernanceDashboardPanel } from "./governance-dashboard-panel";

describe("GovernanceDashboardPanel (Phase 5 Liquid Glass Dashboard)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("displays completion rate, unknown cost, failure stage badges, and disabled isolation guard reason", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          scope: "all_users_admin",
          total_tasks: 4,
          completed_tasks: 3,
          completion_rate: 0.75,
          total_tokens: 12500,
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
});
