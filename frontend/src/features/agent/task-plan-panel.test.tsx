// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { TaskRecord } from "@/lib/api/tasks";
import { TaskPlanPanel } from "./task-plan-panel";

function sampleTask(): TaskRecord {
  return {
    task_id: "task-demo-001",
    user_id: "u1",
    session_id: "s1",
    original_goal: "比较两份月报，按部门汇总差额，输出 Excel 和三条结论",
    active_requirements: ["比较两份月报", "只算华东区"],
    plan_version: 2,
    plan_change_notes: ["v2 追加要求：只算华东区（受影响步骤：compute_diff,emit_deliverable）"],
    status: "failed",
    budget: {
      max_tool_calls: 12,
      max_duration_seconds: 180,
      max_replans: 2,
      used_tool_calls: 4,
      used_replans: 1,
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
        evidence_refs: ["sha256:abc123"],
        artifact_ids: [],
        output_summary: "已读取 2026-10 与 2026-11 月报",
        error_message: null,
        updated_at: "2026-12-26T10:00:00Z",
      },
      {
        step_id: "compute_diff",
        title: "按口径计算差额",
        depends_on: ["read_reports"],
        status: "failed",
        acceptance_criteria: [],
        used_tool_calls: 1,
        evidence_refs: [],
        artifact_ids: [],
        output_summary: "",
        error_message: "缺少必需列：差额",
        updated_at: "2026-12-26T10:01:00Z",
      },
    ],
    instructions: [
      {
        instruction_id: "inst-q-1",
        client_request_id: "req-q-1",
        kind: "queue",
        content: "完成后帮我查明天北京天气",
        plan_version: 2,
        applied_at_step: null,
        status: "pending",
        created_at: "2026-12-26T10:02:00Z",
      },
    ],
    blocker: "交付验收未通过：缺少必需列",
    next_action: "重试失败步骤以重新生成表格",
    updated_at: "2026-12-26T10:02:00Z",
  };
}

describe("Phase 2.4 TaskPlanPanel UI", () => {
  it("展示计划版本、步骤证据、阻碍提示，并支持重试失败步骤、立即补充与取消排队", () => {
    const onAmend = vi.fn();
    const onQueue = vi.fn();
    const onRetryStep = vi.fn();
    const onCancelQueued = vi.fn();

    render(
      <TaskPlanPanel
        onAmend={onAmend}
        onCancelQueued={onCancelQueued}
        onQueue={onQueue}
        onRetryStep={onRetryStep}
        task={sampleTask()}
      />,
    );

    expect(screen.getByText("计划 v2")).toBeInTheDocument();
    expect(screen.getByText("sha256:abc123")).toBeInTheDocument();
    expect(screen.getByText(/交付验收未通过/)).toBeInTheDocument();
    expect(screen.getByText("完成后帮我查明天北京天气")).toBeInTheDocument();

    // 重试失败步骤
    fireEvent.click(screen.getByRole("button", { name: /重试步骤：按口径计算差额/ }));
    expect(onRetryStep).toHaveBeenCalledWith("compute_diff");

    // 取消排队问题
    fireEvent.click(screen.getByRole("button", { name: /取消排队：完成后帮我查明天北京天气/ }));
    expect(onCancelQueued).toHaveBeenCalledWith("inst-q-1");

    // 立即补充要求
    const input = screen.getByLabelText("向当前任务补充要求");
    fireEvent.change(input, { target: { value: "保留两位小数" } });
    fireEvent.click(screen.getByRole("button", { name: "补充" }));
    expect(onAmend).toHaveBeenCalledWith("保留两位小数");

    // 切换到排队发送
    fireEvent.click(screen.getByRole("button", { name: "排队发送下个问题" }));
    const qInput = screen.getByLabelText("排队发送独立问题");
    fireEvent.change(qInput, { target: { value: "解释索引原理" } });
    fireEvent.click(screen.getByRole("button", { name: "排队" }));
    expect(onQueue).toHaveBeenCalledWith("解释索引原理");
  });
});
