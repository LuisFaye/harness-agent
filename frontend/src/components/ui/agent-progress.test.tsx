// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AgentProgress } from "./agent-progress";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("BoardUI AgentProgress 复刻组件", () => {
  it("支持展开/最小化切换并在折叠态保留剩余步数与当前进行中步骤", () => {
    vi.useFakeTimers();
    const steps = ["读取项目文件", "更新浅色主题 Token", "运行构建验证"];
    render(<AgentProgress stepDuration={600} steps={steps} />);

    expect(screen.getByTestId("agent-progress-expanded")).toBeInTheDocument();
    expect(screen.getByText("还剩 3 步")).toBeInTheDocument();
    expect(screen.getByText("读取项目文件")).toHaveClass("agent-progress-loading-text");

    fireEvent.click(screen.getByRole("button", { name: "最小化步骤" }));
    expect(screen.getByTestId("agent-progress-minimized")).toBeInTheDocument();
    expect(screen.getByText("还剩 3 步")).toBeInTheDocument();
    expect(screen.getByText("读取项目文件")).toHaveClass("agent-progress-loading-text");

    fireEvent.click(screen.getByRole("button", { name: "展开步骤" }));
    expect(screen.getByTestId("agent-progress-expanded")).toBeInTheDocument();
  });

  it("按 stepDuration 推进全部步骤并在 completionDelay 后触发 onFinished", () => {
    vi.useFakeTimers();
    const onFinished = vi.fn();
    render(
      <AgentProgress
        completedLabel="全部步骤已完成"
        completionDelay={400}
        onFinished={onFinished}
        stepDuration={300}
        steps={["分析需求", "生成结果"]}
      />,
    );

    act(() => {
      vi.advanceTimersByTime(350);
    });
    expect(screen.getByText("还剩 1 步")).toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(350);
    });
    expect(screen.getByText("全部步骤已完成")).toBeInTheDocument();
    expect(onFinished).not.toHaveBeenCalled();

    act(() => {
      vi.advanceTimersByTime(450);
    });
    expect(onFinished).toHaveBeenCalledOnce();
  });
});
