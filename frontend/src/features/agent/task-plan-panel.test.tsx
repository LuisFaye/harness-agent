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

    const { rerender } = render(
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

    // 失败任务需要先重试回到可执行态，终态不能继续接收要求。
    expect(screen.queryByLabelText("向当前任务补充要求")).not.toBeInTheDocument();
    rerender(<TaskPlanPanel task={{ ...sampleTask(), status: "queued" }} onAmend={onAmend} onQueue={onQueue} />);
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

  it("渲染多智能体成员卡片并支持查看依据与受控单成员取消", () => {
    const onInspectMember = vi.fn();
    const onCancelMember = vi.fn();
    const collabTask: TaskRecord = {
      ...sampleTask(),
      status: "running",
      execution_kind: "team_coordinate",
      team_mode: "coordinate",
      route_reason: "检测到两份待核对资料，启动原生 Agno Team 顺序多成员协作核对",
      allowed_actions: ["cancel", "amend", "queue", "cancel_member", "inspect_member"],
      verified_step_count: 1,
      required_step_count: 3,
      member_runs: [
        {
          member_run_id: "mrun-s1",
          member_instance_id: "contract-reader",
          step_id: "s1",
          profile_id: "document",
          profile_revision: 1,
          role: "document",
          display_name: "合同核对员",
          attempt_no: 1,
          scope_summary: "合同.pdf（版本 abc12345）",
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
        {
          member_run_id: "mrun-s2",
          member_instance_id: "minutes-reader",
          step_id: "s2",
          profile_id: "document",
          profile_revision: 1,
          role: "document",
          display_name: "纪要核对员",
          attempt_no: 1,
          scope_summary: "验收纪要.pdf（版本 def67890）",
          bound_file_ids: ["f2"],
          state: "running",
          tool_call_count: 1,
          finding_count: 0,
          evidence_refs: [],
          missing: [],
          cancel_requested: false,
          plan_version: 1,
          updated_at: "2026-12-26T10:00:01Z",
        },
      ],
    };

    render(
      <TaskPlanPanel
        onCancelMember={onCancelMember}
        onInspectMember={onInspectMember}
        task={collabTask}
      />,
    );

    expect(screen.getByText("多成员核对")).toBeInTheDocument();
    expect(screen.getByText("合同核对员")).toBeInTheDocument();
    expect(screen.getByText("纪要核对员")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "查看依据" }));
    expect(onInspectMember).toHaveBeenCalledWith("mrun-s1");

    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(onCancelMember).toHaveBeenCalledWith("mrun-s2");
  });
});
