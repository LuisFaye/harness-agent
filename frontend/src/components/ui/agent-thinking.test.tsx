// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { AgentThinking } from "./agent-thinking";

afterEach(cleanup);

describe("BoardUI AgentThinking 复刻组件", () => {
  it("支持渲染点波、点旋转、星星与无限四种动效变体", () => {
    const { rerender, container } = render(
      <AgentThinking label="分析中" variant="wave" />,
    );
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(screen.getByText("分析中")).toHaveClass("bui-agent-thinking-label");
    expect(screen.getByText(/^\d+\.\ds$/)).toBeInTheDocument();

    rerender(<AgentThinking label="检索中" variant="spin" />);
    expect(screen.getByText("检索中")).toBeInTheDocument();

    rerender(<AgentThinking label="润色中" variant="stars" />);
    expect(container.querySelectorAll(".bui-agent-thinking-star")).toHaveLength(5);

    rerender(<AgentThinking label="协作中" tone="accent" variant="infinity" />);
    expect(container.querySelector(".bui-agent-thinking-comet")).toBeInTheDocument();
  });

  it("支持关闭计时器与关闭扫光动效", () => {
    render(<AgentThinking label="等待中" shimmer={false} showTimer={false} variant="wave" />);
    expect(screen.getByText("等待中")).not.toHaveClass("bui-agent-thinking-label");
    expect(screen.queryByText(/^\d+\.\ds$/)).not.toBeInTheDocument();
  });
});
