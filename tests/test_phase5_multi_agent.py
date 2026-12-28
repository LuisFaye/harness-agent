"""阶段 5.2 验收测试（E3）：子任务单分支重试、矛盾结论溯源、父任务取消传播、权限不提升与总用量守恒。"""

from __future__ import annotations

from pathlib import Path
import threading
import time

import pytest

from daily_agent.multi_agent_orchestrator import (
    ControlledParallelOrchestrator,
    SubtaskOutcome,
    SubtaskSpec,
)


def test_e3_branch_retry_conflict_traceability_usage_conservation_and_no_permission_escalation(tmp_path: Path):
    """E3：注入单分支失败（成功分支不重跑）、一对矛盾结论（可溯源上报）、权限交集不提升、总用量严格守恒。"""
    orch = ControlledParallelOrchestrator(output_root=tmp_path / "out", max_concurrency=2, enable_parallel=True, max_branch_retries=1)
    fail_once = {"done": False}
    seen_tools: dict[str, set[str]] = {}

    def worker(spec: SubtaskSpec, allowed_tools: set[str], sub_dir: Path, cancel: threading.Event) -> SubtaskOutcome:
        seen_tools[spec.subtask_id] = set(allowed_tools)
        (sub_dir / "trace.txt").write_text(spec.input_ref, encoding="utf-8")

        # 注入分支 b2 首次失败 -> 仅重试 b2，绝不重跑 b1
        if spec.subtask_id == "b2" and not fail_once["done"]:
            fail_once["done"] = True
            return SubtaskOutcome(
                subtask_id=spec.subtask_id,
                title=spec.title,
                topic=spec.topic,
                status="failed",
                used_tokens=200,
                estimated_cost_usd=0.0002,
                error_message="临时读取超时",
            )

        stance = "revenue_up" if spec.subtask_id == "b1" else "revenue_down"
        return SubtaskOutcome(
            subtask_id=spec.subtask_id,
            title=spec.title,
            topic=spec.topic,
            status="completed",
            conclusion=f"{spec.title} 结论：{stance}",
            stance=stance,
            evidence_refs=[f"ev:{spec.input_ref}:p1"],
            used_tokens=500,
            estimated_cost_usd=0.0005,
        )

    subtasks = [
        SubtaskSpec(
            subtask_id="b1",
            title="审阅财务月报 A",
            input_ref="report_a.xlsx",
            topic="q4_revenue_trend",
            requested_tools={"read_excel", "admin_drop_db"},  # admin_drop_db 应被权限交集剥离
        ),
        SubtaskSpec(
            subtask_id="b2",
            title="审阅销售月报 B",
            input_ref="report_b.xlsx",
            topic="q4_revenue_trend",
            requested_tools={"read_excel"},
        ),
    ]
    res = orch.execute_parent_task(
        parent_task_id="pt-e3-1",
        parent_allowed_tools={"read_excel"},
        total_token_budget=5000,
        subtasks=subtasks,
        worker_fn=worker,
        parent_synthesis_tokens=300,
        parent_synthesis_cost_usd=0.0003,
    )

    # 1) 成功分支 b1 只跑 1 次；失败分支 b2 重试后共跑 2 次
    assert res["execution_counts"] == {"b1": 1, "b2": 2}
    # 2) 权限不提升：b1 不能拿到 admin_drop_db
    assert seen_tools["b1"] == {"read_excel"}
    # 3) 矛盾结论被完整保留并可溯源至双方原始证据
    assert res["status"] == "completed_with_conflicts"
    assert len(res["conflicts"]) == 1
    assert len(res["conflicts"][0]["positions"]) == 2
    assert {p["stance"] for p in res["conflicts"][0]["positions"]} == {"revenue_up", "revenue_down"}
    # 4) 实际总用量严格等于主任务与各分支消耗之和（300 + 500 + (200+500) = 1500）
    assert res["usage"]["subtasks_tokens"] == 1200
    assert res["usage"]["total_tokens"] == res["usage"]["parent_tokens"] + res["usage"]["subtasks_tokens"] == 1500
    assert res["usage"]["total_cost_usd"] == round(0.0003 + 0.0005 + 0.0007, 6)

    # 5) 禁止多层派生与子任务共享写
    with pytest.raises(ValueError):
        orch.execute_parent_task(
            parent_task_id="pt-bad-depth",
            parent_allowed_tools={"read_excel"},
            total_token_budget=1000,
            subtasks=[SubtaskSpec(subtask_id="deep", title="深层", input_ref="x", topic="t", depth=2)],
            worker_fn=worker,
        )
    with pytest.raises(ValueError):
        orch.execute_parent_task(
            parent_task_id="pt-bad-write",
            parent_allowed_tools={"write_file"},
            total_token_budget=1000,
            subtasks=[SubtaskSpec(subtask_id="w1", title="写文件", input_ref="x", topic="t", is_write_operation=True)],
            worker_fn=worker,
        )


def test_e3_parent_cancel_propagation_stops_subsequent_subtasks(tmp_path: Path):
    """E3：父任务取消后停止派发后续子任务，在途分支感知取消，取消后无新增操作。"""
    orch = ControlledParallelOrchestrator(output_root=tmp_path / "out", max_concurrency=2, enable_parallel=True)
    cancel_evt = threading.Event()
    started: list[str] = []

    def worker(spec: SubtaskSpec, allowed_tools: set[str], sub_dir: Path, cancel: threading.Event) -> SubtaskOutcome:
        started.append(spec.subtask_id)
        if spec.subtask_id == "s1":
            # 模拟第一批执行期间触发父任务取消
            time.sleep(0.02)
            cancel.set()
            return SubtaskOutcome(subtask_id=spec.subtask_id, title=spec.title, topic=spec.topic, status="cancelled", used_tokens=100)
        time.sleep(0.03)
        return SubtaskOutcome(
            subtask_id=spec.subtask_id,
            title=spec.title,
            topic=spec.topic,
            status="cancelled" if cancel.is_set() else "completed",
            used_tokens=100,
        )

    subtasks = [
        SubtaskSpec(subtask_id="s1", title="分支1", input_ref="r1", topic="t1"),
        SubtaskSpec(subtask_id="s2", title="分支2", input_ref="r2", topic="t2"),
        SubtaskSpec(subtask_id="s3", title="后续分支3", input_ref="r3", topic="t3"),
        SubtaskSpec(subtask_id="s4", title="后续分支4", input_ref="r4", topic="t4"),
    ]
    res = orch.execute_parent_task(
        parent_task_id="pt-cancel",
        parent_allowed_tools=set(),
        total_token_budget=2000,
        subtasks=subtasks,
        worker_fn=worker,
        cancel_event=cancel_evt,
    )
    assert res["status"] == "cancelled"
    # 第二批 s3、s4 绝不能启动
    assert "s3" not in started and "s4" not in started
    assert res["execution_counts"]["s3"] == 0 and res["execution_counts"]["s4"] == 0


def test_r19_defaults_to_single_agent_and_disabling_parallel_keeps_single_agent_working(tmp_path: Path):
    """R19：编排器默认单 Agent 模式，关闭并行开关后新任务正常按单 Agent 执行且不共享写目录。"""
    orch = ControlledParallelOrchestrator(output_root=tmp_path / "out_default")
    status = orch.capability_status()
    assert status["default_mode"] == "single_agent"
    assert status["parallel_enabled"] is False
    assert status["live_pilot_verified"] is False

    seen_dirs: list[str] = []

    def worker(spec: SubtaskSpec, allowed: set[str], sub_dir: Path, cancel: threading.Event) -> SubtaskOutcome:
        seen_dirs.append(str(sub_dir))
        return SubtaskOutcome(
            subtask_id=spec.subtask_id,
            title=spec.title,
            topic=spec.topic,
            status="completed",
            conclusion="ok",
            evidence_refs=[f"ev:{spec.subtask_id}"],
            used_tokens=100,
            estimated_cost_usd=0.0001,
        )

    res = orch.execute_parent_task(
        parent_task_id="pt-single",
        parent_allowed_tools={"read_file"},
        total_token_budget=1000,
        subtasks=[
            SubtaskSpec(subtask_id="a", title="A", input_ref="a", topic="t1", requested_tools={"read_file"}),
            SubtaskSpec(subtask_id="b", title="B", input_ref="b", topic="t2", requested_tools={"read_file"}),
        ],
        worker_fn=worker,
    )
    assert res["mode"] == "single_agent"
    assert res["max_concurrency"] == 1
    assert res["status"] == "completed"
    assert len(set(seen_dirs)) == 2  # 子任务输出目录隔离互不共享
