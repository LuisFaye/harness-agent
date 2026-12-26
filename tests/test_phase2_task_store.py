"""阶段 2.1 验收测试：任务去重、单执行者领取、修订失效传播、单次确认消费与取消/旧进程写回防护（B1、B4、B5、B6）。"""

from __future__ import annotations

import pytest

from daily_agent.task_models import (
    STEP_STATUS_COMPLETED,
    STEP_STATUS_INVALIDATED,
    STEP_STATUS_PENDING,
    TASK_STATUS_CANCELLED,
    TASK_STATUS_COMPLETED,
    TaskStep,
)
from daily_agent.task_store import (
    StaleWorkerError,
    TaskConflictError,
    TaskStore,
    TaskStoreError,
    validate_plan_dag,
)


def _monthly_steps() -> list[TaskStep]:
    return [
        TaskStep(step_id="read_reports", title="读取两份月报", depends_on=[]),
        TaskStep(step_id="align_depts", title="对齐部门与单位", depends_on=["read_reports"]),
        TaskStep(step_id="compute_diff", title="计算差额汇总", depends_on=["align_depts"]),
        TaskStep(step_id="emit_deliverable", title="生成 Excel 与三条结论", depends_on=["compute_diff"]),
    ]


def test_b1_duplicate_submission_dedupe_and_single_winner_claim(tmp_path):
    store = TaskStore(root=tmp_path / "tasks")

    t1, created1 = store.create_or_dedupe_task(
        user_id="u1",
        session_id="s1",
        original_goal="对比 10 月和 11 月月报",
        steps=_monthly_steps(),
        client_request_id="req-001",
    )
    t2, created2 = store.create_or_dedupe_task(
        user_id="u1",
        session_id="s1",
        original_goal="对比 10 月和 11 月月报",
        steps=_monthly_steps(),
        client_request_id="req-001",
    )
    assert created1 is True and created2 is False
    assert t1.task_id == t2.task_id

    # 相同 client_request_id 但不同任务正文 -> 拒绝复用
    with pytest.raises(TaskConflictError):
        store.create_or_dedupe_task(
            user_id="u1",
            session_id="s1",
            original_goal="删除所有历史文件",
            client_request_id="req-001",
        )

    # 两个执行者并发领取同一任务 -> 只有一个有效执行者
    claim_a = store.claim_task(t1.task_id, user_id="u1", worker_id="worker-A")
    claim_b = store.claim_task(t1.task_id, user_id="u1", worker_id="worker-B")
    assert claim_a is not None
    assert claim_b is None


def test_b4_amendment_invalidates_only_downstream_and_queue_stays_separate(tmp_path):
    store = TaskStore(root=tmp_path / "tasks")
    task, _ = store.create_or_dedupe_task(
        user_id="u1",
        session_id="s1",
        original_goal="对比两份月报",
        steps=_monthly_steps(),
    )
    _, token = store.claim_task(task.task_id, user_id="u1", worker_id="w1")
    store.update_step(task.task_id, user_id="u1", step_id="read_reports", lease_token=token, status=STEP_STATUS_COMPLETED)
    store.update_step(task.task_id, user_id="u1", step_id="align_depts", lease_token=token, status=STEP_STATUS_COMPLETED)
    store.update_step(task.task_id, user_id="u1", step_id="compute_diff", lease_token=token, status=STEP_STATUS_COMPLETED)

    # 执行中追加“只算华东区” -> 仅让 compute_diff 及下游失效，read_reports / align_depts 保持已完成可复用
    amended, _ = store.submit_instruction(
        task.task_id,
        user_id="u1",
        client_request_id="amend-1",
        kind="amend",
        content="只算华东区",
        invalidated_step_ids=["compute_diff"],
    )
    step_map = {s.step_id: s.status for s in amended.steps}
    assert step_map["read_reports"] == STEP_STATUS_COMPLETED
    assert step_map["align_depts"] == STEP_STATUS_COMPLETED
    assert step_map["compute_diff"] == STEP_STATUS_INVALIDATED
    assert step_map["emit_deliverable"] == STEP_STATUS_PENDING
    assert amended.plan_version == 2
    assert "只算华东区" in amended.active_requirements

    # 排队一个独立问题 -> 不混入当前 active_requirements，刷新后仍可查并可取消
    queued_task, q_inst = store.submit_instruction(
        task.task_id,
        user_id="u1",
        client_request_id="queue-1",
        kind="queue",
        content="顺便解释一下什么是数据库索引",
    )
    assert "数据库索引" not in " ".join(queued_task.active_requirements)
    reloaded = TaskStore(root=tmp_path / "tasks").get_task(task.task_id, user_id="u1")
    assert any(i.instruction_id == q_inst.instruction_id and i.status == "pending" for i in reloaded.instructions)

    after_cancel = store.cancel_queued_instruction(task.task_id, user_id="u1", instruction_id=q_inst.instruction_id)
    assert any(i.instruction_id == q_inst.instruction_id and i.status == "cancelled" for i in after_cancel.instructions)


def test_b5_confirmation_ticket_consumes_once_and_invalidates_on_change(tmp_path):
    store = TaskStore(root=tmp_path / "tasks")
    task, _ = store.create_or_dedupe_task(user_id="u1", session_id="s1", original_goal="发送月报", steps=_monthly_steps())
    _, token = store.claim_task(task.task_id, user_id="u1", worker_id="w1")
    ticket = store.issue_confirmation(
        task.task_id,
        user_id="u1",
        lease_token=token,
        step_id="emit_deliverable",
        target="finance@example.com",
        args_summary={"file": "diff.xlsx"},
        auth_scope="member",
        summary="发送差额报表给财务部",
    )

    # 模拟服务重启后重新打开存储并连续点击两次确认
    restarted = TaskStore(root=tmp_path / "tasks")
    t_first, consumed_first = restarted.consume_confirmation(
        task.task_id,
        user_id="u1",
        confirmation_id=ticket.confirmation_id,
        approved=True,
        expected_target="finance@example.com",
        expected_args_summary={"file": "diff.xlsx"},
        expected_auth_scope="member",
    )
    t_second, consumed_second = restarted.consume_confirmation(
        task.task_id,
        user_id="u1",
        confirmation_id=ticket.confirmation_id,
        approved=True,
    )
    assert consumed_first is True and t_first.status == "confirmed"
    assert consumed_second is False  # 重复点击不再重复消费

    # 参数变化导致原确认失效
    _, token2 = restarted.claim_task(task.task_id, user_id="u1", worker_id="w2")
    ticket2 = restarted.issue_confirmation(
        task.task_id,
        user_id="u1",
        lease_token=token2,
        step_id="emit_deliverable",
        target="finance@example.com",
        args_summary={"file": "v1.xlsx"},
        auth_scope="member",
        summary="发送 v1",
    )
    t_changed, consumed_changed = restarted.consume_confirmation(
        task.task_id,
        user_id="u1",
        confirmation_id=ticket2.confirmation_id,
        approved=True,
        expected_args_summary={"file": "v2.xlsx"},
    )
    assert consumed_changed is False and t_changed.status == "invalidated"


def test_b6_cancel_and_stale_worker_fencing_and_dag_cycle_check(tmp_path):
    # DAG 环检测
    with pytest.raises(TaskStoreError, match="循环依赖"):
        validate_plan_dag(
            [
                TaskStep(step_id="a", title="A", depends_on=["b"]),
                TaskStep(step_id="b", title="B", depends_on=["a"]),
            ]
        )

    store = TaskStore(root=tmp_path / "tasks")
    task, _ = store.create_or_dedupe_task(user_id="u1", session_id="s1", original_goal="测试取消竞态", steps=_monthly_steps())
    _, old_token = store.claim_task(task.task_id, user_id="u1", worker_id="old-worker")

    # 取消后，旧执行进程试图写回完成 -> 必须被拒绝
    cancelled = store.cancel_task(task.task_id, user_id="u1")
    assert cancelled.status == TASK_STATUS_CANCELLED
    with pytest.raises(StaleWorkerError):
        store.finish_task(task.task_id, user_id="u1", lease_token=old_token, status=TASK_STATUS_COMPLETED)

    # 已确认完成终态的任务再收到取消请求 -> 保持 completed 不被覆盖
    task2, _ = store.create_or_dedupe_task(user_id="u1", session_id="s1", original_goal="已完成任务", steps=_monthly_steps())
    _, tok2 = store.claim_task(task2.task_id, user_id="u1", worker_id="w2")
    store.finish_task(task2.task_id, user_id="u1", lease_token=tok2, status=TASK_STATUS_COMPLETED)
    after_cancel = store.cancel_task(task2.task_id, user_id="u1")
    assert after_cancel.status == TASK_STATUS_COMPLETED
