import { describe, expect, it } from "vitest";

import { readJsonFixture, readTextFixture } from "../../test/fixture-loader";
import { runEventListResponseSchema } from "../api/schemas";
import { parseNdjsonDocument } from "./ndjson";
import {
  applyRunEvent,
  applyStoredRunEvent,
  createRunProjection,
  reduceRunEvents,
  StreamRunMismatchError,
  StreamSequenceGapError,
} from "./run-projection";
import { parseStreamEvent } from "./schemas";

describe("运行状态投影", () => {
  it("真实月报流在工作台和历史回放中保持同一任务与金额", () => {
    const events = parseNdjsonDocument(readTextFixture("stream-monthly-report.ndjson"));
    for (const reduce of [applyRunEvent, applyStoredRunEvent]) {
      const state = events.reduce(reduce, createRunProjection());
      expect(state.status).toBe("completed");
      expect(state.streamedText).toContain("+300.00");
      expect(state.workingState?.task_id).toBeTruthy();
      expect(state.workingState?.task_id).toEqual(state.terminalResult?.task_id);
    }
  });

  it("把成功流投影为唯一最终回答、完成状态和合并后的 Tool 步骤", () => {
    const state = reduceRunEvents(
      parseNdjsonDocument(readTextFixture("stream-success.ndjson")),
    );

    expect(state.status).toBe("completed");
    expect(state.streamedText).toBe("成都当前 28°C。");
    expect(state.responseCompleted).toBe(true);
    expect(state.lastSequence).toBe(12);
    expect(state.timelineItems).toHaveLength(1);
    expect(state.timelineItems[0]?.stage).toBe("tool_finished");
    expect(state.workingState?.phase).toBe("completed");
    expect(state.terminalResult?.status).toBe("success");
  });

  it("区分失败、取消和等待确认终态", () => {
    const failed = reduceRunEvents(
      parseNdjsonDocument(readTextFixture("stream-failed.ndjson")),
    );
    const cancelled = reduceRunEvents(
      parseNdjsonDocument(readTextFixture("stream-cancelled.ndjson")),
    );
    const waiting = reduceRunEvents(
      parseNdjsonDocument(readTextFixture("stream-waiting-confirmation.ndjson")),
    );

    expect(failed.status).toBe("failed");
    expect(failed.error?.retriable).toBe(true);
    expect(failed.error?.message).toBe("模拟远程服务不可用");
    expect(cancelled.status).toBe("cancelled");
    expect(cancelled.terminalResult?.status).toBe("cancelled");
    expect(waiting.status).toBe("waiting_confirmation");
    expect(waiting.terminalResult?.status).toBe("needs_confirmation");
  });

  it("重复事件保持幂等，缺段和串 run 被明确拒绝", () => {
    const events = parseNdjsonDocument(readTextFixture("stream-recovery-initial.ndjson"));
    const initial = reduceRunEvents(events);

    expect(applyRunEvent(initial, events[2]!)).toBe(initial);
    expect(() => applyRunEvent(initial, parseStreamEvent({
      ...events[2],
      sequence: 5,
    }))).toThrow(StreamSequenceGapError);
    expect(() => applyRunEvent(initial, parseStreamEvent({
      ...events[2],
      run_id: "ask-other-run",
      sequence: 4,
    }))).toThrow(StreamRunMismatchError);
  });

  it("断流后从事件页游标继续投影，不重复追加 delta", () => {
    const initialEvents = parseNdjsonDocument(
      readTextFixture("stream-recovery-initial.ndjson"),
    );
    const page = runEventListResponseSchema.parse(
      readJsonFixture("stream-recovery-page.json"),
    );
    const recovered = page.events
      .map(parseStreamEvent)
      .reduce(applyRunEvent, reduceRunEvents(initialEvents));

    expect(recovered.lastSequence).toBe(6);
    expect(recovered.status).toBe("completed");
    expect(recovered.streamedText).toBe("断流前恢复后");
    expect(recovered.responseCompleted).toBe(true);
  });

  it("可以从已知游标创建恢复投影", () => {
    const state = createRunProjection({
      runId: "ask-fixture-recovery",
      lastSequence: 3,
    });
    const page = runEventListResponseSchema.parse(
      readJsonFixture("stream-recovery-page.json"),
    );
    const recovered = page.events.map(parseStreamEvent).reduce(applyRunEvent, state);

    expect(recovered.lastSequence).toBe(6);
  });

  it("并发成员同时调用同名读工具时不会按工具名碰撞合并", () => {
    const events = [
      parseStreamEvent({
        version: "2.0",
        run_id: "ask-team-par",
        sequence: 1,
        type: "run_started",
        timestamp: "2026-12-26T10:00:00Z",
        payload: { status: "running" },
      }),
      parseStreamEvent({
        version: "2.0",
        run_id: "ask-team-par",
        sequence: 2,
        type: "trace_updated",
        timestamp: "2026-12-26T10:00:01Z",
        payload: {
          trace: {
            key: "s1:a1:m1:tc1",
            stage: "member_tool",
            status: "completed",
            title: "合同核对员 · attachment_read",
            summary: "合同.pdf 第 1 页（ev-01）",
            details: {
              task_id: "task-par-1",
              step_id: "s1",
              member_run_id: "m1",
              attempt_no: 1,
              tool_call_id: "tc1",
              tool_name: "attachment_read",
            },
          },
        },
      }),
      parseStreamEvent({
        version: "2.0",
        run_id: "ask-team-par",
        sequence: 3,
        type: "trace_updated",
        timestamp: "2026-12-26T10:00:01Z",
        payload: {
          trace: {
            key: "s2:a1:m2:tc2",
            stage: "member_tool",
            status: "completed",
            title: "纪要核对员 · attachment_read",
            summary: "验收纪要.pdf 第 1 页（ev-02）",
            details: {
              task_id: "task-par-1",
              step_id: "s2",
              member_run_id: "m2",
              attempt_no: 1,
              tool_call_id: "tc2",
              tool_name: "attachment_read",
            },
          },
        },
      }),
    ];

    const state = reduceRunEvents(events);
    expect(state.timelineItems).toHaveLength(2);
    expect(state.timelineItems.map((i) => i.title)).toEqual([
      "合同核对员 · attachment_read",
      "纪要核对员 · attachment_read",
    ]);
  });

  it("response_block 在 delta 为空时追加 block.markdown", () => {
    const state = applyRunEvent(createRunProjection(), parseStreamEvent({
      version: "2.0",
      run_id: "ask-block",
      sequence: 1,
      type: "response_block",
      timestamp: "2026-07-30T10:00:00+08:00",
      payload: {
        delta: "",
        block: {
          markdown: "结构化段落",
          source_ids: ["src-1"],
        },
      },
    }));

    expect(state.streamedText).toBe("结构化段落");
  });

  it("response_block 携带 text 时以全文替换而非追加", () => {
    const initial = {
      ...createRunProjection({ runId: "ask-block-text" }),
      streamedText: "旧段落",
      lastSequence: 1,
    };
    const state = applyRunEvent(initial, parseStreamEvent({
      version: "2.0",
      run_id: "ask-block-text",
      sequence: 2,
      type: "response_block",
      timestamp: "2026-07-30T10:00:01+08:00",
      payload: {
        delta: "",
        text: "第一段\n\n第二段",
        block: {
          markdown: "第二段",
          source_ids: ["src-1"],
        },
      },
    }));

    expect(state.streamedText).toBe("第一段\n\n第二段");
  });

  it("response_completed 在文本未变化时保留已有 streamedText", () => {
    const initial = {
      ...createRunProjection({ runId: "ask-same-text" }),
      streamedText: "相同回答",
      lastSequence: 1,
    };
    const state = applyRunEvent(initial, parseStreamEvent({
      version: "2.0",
      run_id: "ask-same-text",
      sequence: 2,
      type: "response_completed",
      timestamp: "2026-07-30T10:00:01+08:00",
      payload: { text: "相同回答" },
    }));

    expect(state.streamedText).toBe("相同回答");
    expect(state.responseCompleted).toBe(true);
  });

  it("把数据库 secure_input 投影为结构化交互而不是普通缺参文本", () => {
    const event = parseStreamEvent({
      version: "2.0",
      run_id: "ask-database",
      sequence: 1,
      type: "run_waiting",
      timestamp: "2026-07-30T10:00:00+08:00",
      payload: {
        status: "needs_input",
        missing_info: [],
        interaction: {
          type: "database_connection",
          request_id: "dbi-test",
          title: "连接 MySQL",
          description: "密码不会发送给模型。",
          name: "mysql-front",
          host: "db.local",
          port: 3306,
          database: "agent_front",
          username: "agent",
          scope: "agent",
        },
      },
    });

    const state = applyRunEvent(createRunProjection(), event);

    expect(state.status).toBe("waiting_input");
    expect(state.interaction?.request_id).toBe("dbi-test");
    expect(state.interaction?.host).toBe("db.local");
  });

  it("run_completed 的失败终态会带上具体错误原因", () => {
    const started = parseStreamEvent({
      version: "2.0",
      run_id: "ask-missing-tool",
      sequence: 1,
      type: "run_started",
      timestamp: "2026-12-30T10:09:41Z",
      payload: { status: "running" },
    });
    const completed = parseStreamEvent({
      version: "2.0",
      run_id: "ask-missing-tool",
      sequence: 2,
      type: "run_completed",
      timestamp: "2026-12-30T10:10:04Z",
      payload: {
        status: "error",
        result: {
          run_id: "ask-missing-tool",
          status: "error",
          stop_reason: "模型未调用必要工具",
          error_stage: "model_runtime",
          response_text: "需要实时信息或外部查询，但模型没有发起任何工具调用。",
        },
      },
    });

    const state = [started, completed].reduce(applyRunEvent, createRunProjection());
    expect(state.status).toBe("failed");
    expect(state.error?.message).toBe("模型未调用必要工具");
    expect(state.error?.stage).toBe("model_runtime");
  });
});
