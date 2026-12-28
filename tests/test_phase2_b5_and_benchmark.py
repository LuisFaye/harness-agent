"""阶段 2 验收 B5（断流补拉、等待确认重启与防重确认）与 S1/S6 离线对照实验验证。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from daily_agent.run_lifecycle_repository import RunLifecycleRecord, StoredRunEvent
from daily_agent.services.run_lifecycle_service import RunLifecycleService
from daily_agent.stream_protocol import StreamEventSequencer
from daily_agent.task_models import (
    TASK_STATUS_COMPLETED,
    TASK_STATUS_QUEUED,
    TASK_STATUS_WAITING_CONFIRMATION,
    TaskStep,
)
from daily_agent.task_store import TaskStore
from evals.experiments.phase2_s1_s6_benchmark import run_phase2_benchmark


class _InMemoryLifecycleRepo:
    """模拟刷新与重复补拉时的运行事件持久化仓储。"""

    def __init__(self) -> None:
        self.runs: dict[str, RunLifecycleRecord] = {}
        self.events: dict[str, list[StoredRunEvent]] = {}

    def create_run(self, **kwargs) -> None:
        run_id = kwargs["run_id"]
        self.runs[run_id] = RunLifecycleRecord(
            run_id=run_id,
            user_id=kwargs["user_id"],
            session_id=kwargs["session_id"],
            status=kwargs["status"],
            query_text=kwargs["query_text"],
            response_text=None,
            execution_source=None,
            model_id=None,
            error_stage=None,
            error_message=None,
            duration_ms=None,
            metadata_json=None,
            started_at=datetime.now(timezone.utc),
            finished_at=None,
        )
        self.events.setdefault(run_id, [])

    def append_event(self, event) -> None:
        bucket = self.events.setdefault(event.run_id, [])
        # 按 sequence 幂等去重
        if any(e.sequence == event.sequence for e in bucket):
            return
        bucket.append(
            StoredRunEvent(
                run_id=event.run_id,
                sequence=event.sequence,
                event_type=event.type,
                event_timestamp=event.timestamp,
                payload=event.payload,
            )
        )

    def append_events(self, events) -> None:
        for ev in events:
            self.append_event(ev)

    def finalize_run(self, **kwargs) -> None:
        run_id = kwargs["run_id"]
        cur = self.runs[run_id]
        # 终态只写入一次，防止重复覆盖
        if cur.status in {"success", "error", "cancelled"}:
            return
        self.runs[run_id] = RunLifecycleRecord(
            run_id=cur.run_id,
            user_id=cur.user_id,
            session_id=cur.session_id,
            status=kwargs["status"],
            query_text=cur.query_text,
            response_text=kwargs.get("response_text"),
            execution_source=kwargs.get("execution_source"),
            model_id=kwargs.get("model_id"),
            error_stage=kwargs.get("error_stage"),
            error_message=kwargs.get("error_message"),
            duration_ms=kwargs.get("duration_ms"),
            metadata_json=cur.metadata_json,
            started_at=cur.started_at,
            finished_at=datetime.now(timezone.utc),
        )
        if kwargs.get("terminal_event") is not None:
            self.append_event(kwargs["terminal_event"])

    def get_run(self, *, run_id: str, user_id: str | None = None):
        rec = self.runs.get(run_id)
        if rec is None:
            return None
        if user_id is not None and rec.user_id != user_id:
            return None
        return rec

    def list_events(self, *, run_id: str, after_sequence: int = 0, limit: int = 200):
        bucket = [e for e in self.events.get(run_id, []) if e.sequence > after_sequence]
        bucket.sort(key=lambda e: e.sequence)
        return bucket[:limit], len(bucket) > limit

    def request_cancel(self, **kwargs):
        return None, False


def test_b5_stream_disconnect_replay_restart_waiting_confirmation_and_double_click(tmp_path: Path):
    """B5：断流、刷新、重复补拉、等待确认时重启，随后重复点击确认 -> 单次有效确认、单终态、无重复事件。"""
    repo = _InMemoryLifecycleRepo()
    lifecycle = RunLifecycleService(repository=repo)
    sequencer = StreamEventSequencer("run-b5-001")
    lifecycle.start_run(run_id="run-b5-001", user_id="u1", session_id="s1", query_text="导出并发送月报")

    # 1) 流式推进：持久化事件 run_started(seq=1)，瞬态 status_updated(seq=2)不入库，run_waiting(seq=3)入库后断流
    ev1 = sequencer.next("run_started", {"session_id": "s1"})
    ev2_ephemeral = sequencer.next("status_updated", {"stage": "reading_reports"})
    ev3 = sequencer.next("run_waiting", {"reason": "confirmation_required", "confirmation_target": "send_email"})
    lifecycle.record_event(ev1)
    lifecycle.record_event(ev2_ephemeral)
    lifecycle.record_event(ev3)

    # 2) 任务进入等待确认状态，并模拟服务端重启（重新实例化 TaskStore 读取同一磁盘目录）
    store_before = TaskStore(root=tmp_path / "tasks")
    rec, created = store_before.create_or_dedupe_task(
        user_id="u1",
        session_id="s1",
        client_request_id="req-b5-001",
        original_goal="导出并发送月报",
        steps=[TaskStep(step_id="export_send", title="导出并发送月报")],
    )
    assert created is True
    claimed_pair = store_before.claim_task(rec.task_id, user_id="u1", worker_id="w1")
    assert claimed_pair is not None
    claimed, lease_token = claimed_pair
    ticket = store_before.issue_confirmation(
        rec.task_id,
        user_id="u1",
        lease_token=lease_token,
        step_id="export_send",
        target="send_email",
        args_summary={"to": "finance@example.com", "file": "monthly.xlsx"},
        auth_scope="mail:send",
        summary="向财务组发送月报 Excel",
    )
    assert store_before.get_task(rec.task_id, user_id="u1").status == TASK_STATUS_WAITING_CONFIRMATION

    # 模拟重启：新建 TaskStore 实例
    store_after_restart = TaskStore(root=tmp_path / "tasks")

    # 3) 客户端刷新并重复发起 after_sequence=1 补拉（两次补拉并客户端合并去重；status_updated 未入库）
    replay_1 = lifecycle.list_events(run_id="run-b5-001", user_id="u1", after_sequence=1, limit=200)
    replay_2 = lifecycle.list_events(run_id="run-b5-001", user_id="u1", after_sequence=1, limit=200)
    assert replay_1 is not None and replay_2 is not None
    assert [e.sequence for e in replay_1.events] == [3]
    assert [e.sequence for e in replay_2.events] == [3]

    # 4) 用户在重启后连续重复点击“确认”两次
    t1, consumed_1 = store_after_restart.consume_confirmation(
        rec.task_id,
        user_id="u1",
        confirmation_id=ticket.confirmation_id,
        approved=True,
        expected_target="send_email",
        expected_args_summary={"to": "finance@example.com", "file": "monthly.xlsx"},
        expected_auth_scope="mail:send",
    )
    t2, consumed_2 = store_after_restart.consume_confirmation(
        rec.task_id,
        user_id="u1",
        confirmation_id=ticket.confirmation_id,
        approved=True,
        expected_target="send_email",
        expected_args_summary={"to": "finance@example.com", "file": "monthly.xlsx"},
        expected_auth_scope="mail:send",
    )
    assert consumed_1 is True and t1.status == "confirmed"
    assert consumed_2 is False and t2.status == "confirmed"

    # 5) 确认生效后继续执行并只产生一个终态和唯一终态事件
    reloaded = store_after_restart.get_task(rec.task_id, user_id="u1")
    assert reloaded.status == TASK_STATUS_QUEUED
    claimed2_pair = store_after_restart.claim_task(rec.task_id, user_id="u1", worker_id="w2")
    assert claimed2_pair is not None
    _, lease_token2 = claimed2_pair
    done = store_after_restart.finish_task(
        rec.task_id,
        user_id="u1",
        lease_token=lease_token2,
        status=TASK_STATUS_COMPLETED,
    )
    assert done.status == TASK_STATUS_COMPLETED

    terminal = sequencer.next("run_completed", {"status": "success"})
    lifecycle.complete_run(
        run_id="run-b5-001",
        user_id="u1",
        result={"status": "success", "response_text": "月报已发送完成"},
        terminal_event=terminal,
    )
    # 模拟重复调用 complete_run 也不会产生第二条终态或重复消息
    lifecycle.complete_run(
        run_id="run-b5-001",
        user_id="u1",
        result={"status": "success", "response_text": "重复写入应被忽略"},
        terminal_event=terminal,
    )
    all_page = lifecycle.list_events(run_id="run-b5-001", user_id="u1", after_sequence=0, limit=200)
    assert all_page is not None
    all_events = all_page.events
    assert [e.sequence for e in all_events] == [1, 3, 4]
    assert sum(1 for e in all_events if e.type == "run_completed") == 1
    assert repo.get_run(run_id="run-b5-001", user_id="u1").response_text == "月报已发送完成"


def test_phase2_s1_and_s6_benchmark_invariants():
    """验证 S1/S6 离线对照实验与外部评分器复核（R16：使用不变量与轨迹复算，不锁定旧手工数字）。"""
    report = run_phase2_benchmark(write_outputs=False)

    s1_nat = report["s1_comparison"]["native"]
    s1_on = report["s1_comparison"]["s1_enabled"]
    # 严格从逐例轨迹复算汇总计数
    assert s1_on["executed_calls"] == sum(c["actual_tool_executions"] for c in s1_on["scenarios"])
    assert s1_nat["executed_calls"] == sum(c["actual_tool_executions"] for c in s1_nat["scenarios"])
    assert s1_on["duplicate_side_effects"] == 0
    assert s1_on["misblocked_valid_retries"] == 0
    assert s1_on["valid_retries"] >= 1
    assert s1_on["policy_handled_correctly_count"] == s1_on["total_scenarios"] == 6
    assert s1_on["executed_calls"] < s1_nat["executed_calls"]
    assert s1_on["duplicate_side_effects"] < s1_nat["duplicate_side_effects"]

    s6_only = report["s6_comparison"]["verify_only"]
    s6_rep = report["s6_comparison"]["verify_and_bounded_repair"]
    assert s6_only["fixable_recovered"] == 0
    assert s6_only["false_completions"] == 0
    assert s6_only["external_evaluator_all_passed"] is True

    assert s6_rep["fixable_recovered"] == s6_rep["fixable_total"] == 2
    assert s6_rep["false_completions"] == 0
    assert s6_rep["external_evaluator_all_passed"] is True

    case2 = report["case2_monthly_report_trace"]
    assert case2["attempt_1_excel_writes"] == 1
    assert case2["attempt_2_excel_writes"] == 0
    assert case2["attempt_2_status"] == "completed"
    assert case2["excel_write_count"] == 1
    assert case2["reused_existing_excel"] is True
