"""阶段 2.2 验收测试：Agno Workflow 月报对比、中断续跑（B2）、回执丢失核实（B3）、口径修订（B4）与缺项/问候门禁（B7）。"""

from __future__ import annotations

import io
from pathlib import Path

from openpyxl import Workbook, load_workbook

from daily_agent.artifact_service import ArtifactService
from daily_agent.task_models import (
    STEP_STATUS_COMPLETED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_NEEDS_VERIFICATION,
    TaskBudget,
)
from daily_agent.task_store import TaskStore
from daily_agent.workflows.monthly_report_workflow import (
    MonthlyReportInput,
    MonthlyReportWorkflowRunner,
    should_plan_complex_task,
)


def _write_report(path: Path, rows: list[list]) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "月报"
    ws.append(["部门", "大区", "金额", "单位"])
    for r in rows:
        ws.append(r)
    wb.save(path)
    wb.close()
    return path


def _make_inputs(tmp_path: Path, **kwargs) -> MonthlyReportInput:
    p_a = _write_report(
        tmp_path / "2026-10.xlsx",
        [
            ["上海销售", "华东", 100, "元"],
            ["杭州研发", "华东", 50, "元"],
            ["北京销售", "华北", 80, "元"],
        ],
    )
    p_b = _write_report(
        tmp_path / "2026-11.xlsx",
        [
            ["上海销售", "华东", 135, "元"],
            ["杭州研发", "华东", 60, "元"],
            ["北京销售", "华北", 75, "元"],
        ],
    )
    return MonthlyReportInput(
        period_a_label="2026-10",
        period_b_label="2026-11",
        period_a_path=p_a,
        period_b_path=p_b,
        **kwargs,
    )


def test_b2_stop_after_read_reports_and_resume_reuses_read_step(tmp_path):
    """B2：完成月报读取后停止执行进程，重启后复用读取结果直接进入对齐与汇总，task_id 不变。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    store_dir = tmp_path / "tasks"
    art_dir = tmp_path / "artifacts"
    inputs = _make_inputs(tmp_path)

    runner1 = MonthlyReportWorkflowRunner(
        task_store=TaskStore(root=store_dir),
        artifact_service=ArtifactService(root=art_dir, workspace_root=ws),
        workspace_root=ws,
    )
    task, _ = runner1.create_task(user_id="u1", session_id="s1", goal="对比 10 月和 11 月两份月报")

    # 进程 1 在完成 read_reports 后模拟中断停止
    res1 = runner1.run_task(task_id=task.task_id, user_id="u1", inputs=inputs, worker_id="proc-1", stop_after_step="read_reports")
    assert res1.executed_steps == ["read_reports"]
    assert res1.status != TASK_STATUS_COMPLETED

    # 模拟进程重启：新建 TaskStore 与 Runner 实例，以相同 task_id 续跑
    runner2 = MonthlyReportWorkflowRunner(
        task_store=TaskStore(root=store_dir),
        artifact_service=ArtifactService(root=art_dir, workspace_root=ws),
        workspace_root=ws,
    )
    res2 = runner2.run_task(task_id=task.task_id, user_id="u1", inputs=inputs, worker_id="proc-2")
    assert res2.status == TASK_STATUS_COMPLETED
    assert res2.task.task_id == task.task_id
    assert "read_reports" in res2.reused_steps
    assert "read_reports" not in res2.executed_steps
    assert len(res2.task.attempts) == 2
    assert res2.total_diff == 40.0  # +35 +10 -5
    assert len(res2.conclusions) == 3

    # 下载重开 Excel 验证公式与内容
    raw, _ = ArtifactService(root=art_dir, workspace_root=ws).download_content(
        res2.excel_artifact_id, user_id="u1", session_id="s1"
    )
    wb = load_workbook(io.BytesIO(raw), data_only=False)
    assert wb["差额汇总"]["A1"].value == "部门"
    wb.close()


def test_b3_crash_before_receipt_reuses_file_and_unverifiable_external_write_pauses(tmp_path):
    """B3：文件写出后、提交回执前中断 -> 重启核实后复用原文件且重写次数=0；不可核实外部写进入 needs_verification。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    store_dir = tmp_path / "tasks"
    art_dir = tmp_path / "artifacts"
    inputs = _make_inputs(tmp_path)

    runner1 = MonthlyReportWorkflowRunner(
        task_store=TaskStore(root=store_dir),
        artifact_service=ArtifactService(root=art_dir, workspace_root=ws),
        workspace_root=ws,
    )
    task, _ = runner1.create_task(user_id="u1", session_id="s1", goal="对比两份月报输出 Excel")

    # 模拟 Excel 已落盘，但在更新回执前进程崩溃
    res_crash = runner1.run_task(
        task_id=task.task_id,
        user_id="u1",
        inputs=inputs,
        worker_id="proc-1",
        crash_after_excel_write_before_receipt=True,
    )
    assert res_crash.excel_write_count == 1
    assert res_crash.excel_path is not None and res_crash.excel_path.is_file()

    # 重启恢复：核实文件有效后直接提交回执并复用，绝不再写第二次！
    runner2 = MonthlyReportWorkflowRunner(
        task_store=TaskStore(root=store_dir),
        artifact_service=ArtifactService(root=art_dir, workspace_root=ws),
        workspace_root=ws,
    )
    res_recovered = runner2.run_task(task_id=task.task_id, user_id="u1", inputs=inputs, worker_id="proc-2")
    assert res_recovered.status == TASK_STATUS_COMPLETED
    assert res_recovered.excel_write_count == 0  # 重复写入次数严格为 0！

    # 外部写操作回执丢失且无法核实 -> 进入 needs_verification，外部写次数严格为 0
    ext_calls: list[str] = []
    ext_inputs = _make_inputs(
        tmp_path,
        external_publish_callback=lambda op_id: ext_calls.append(op_id) or "ext-ok",
        external_verify_callback=lambda op_id: None,  # 无法确认外部状态
    )
    task2, _ = runner2.create_task(user_id="u1", session_id="s2", goal="对比月报并外发通知")
    # 预先制造一条状态为 prepared 的悬空外部写回执（模拟已发起外部调用但回执丢失）
    store2 = TaskStore(root=store_dir)
    # 先跑完前 3 步
    runner2.run_task(task_id=task2.task_id, user_id="u1", inputs=ext_inputs, worker_id="p1", stop_after_step="compute_diff")
    t_mid = store2.get_task(task2.task_id, user_id="u1")
    compute_data = next(s for s in t_mid.steps if s.step_id == "compute_diff").output_data
    import hashlib, json

    op_sig = hashlib.sha256(
        json.dumps({"task_id": task2.task_id, "plan_version": t_mid.plan_version, "rows": compute_data["rows"]}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    _, tok = store2.claim_task(task2.task_id, user_id="u1", worker_id="p-inject")
    store2.register_receipt(
        task2.task_id,
        user_id="u1",
        lease_token=tok,
        step_id="emit_deliverable",
        operation_id=f"ext-publish-{op_sig}",
        operation_type="write",
        target="external_publish",
        status="prepared",
    )
    store2.release_lease(task2.task_id, user_id="u1", lease_token=tok)

    res_ext = runner2.run_task(task_id=task2.task_id, user_id="u1", inputs=ext_inputs, worker_id="p-recover")
    assert res_ext.status == TASK_STATUS_NEEDS_VERIFICATION
    assert ext_calls == []  # 禁止重复写入外部系统！


def test_b4_and_b7_amend_region_recomputes_downstream_and_incomplete_or_greeting_checks(tmp_path):
    """B4 口径修订只重算受影响步骤 + B7 缺结论/缺文件/超预算不报成功、简单问候不触发规划。"""
    # B7 问候门禁
    assert should_plan_complex_task("你好") is False
    assert should_plan_complex_task("今天是几号？") is False
    assert should_plan_complex_task("比较两份月报，按部门汇总差额，输出 Excel") is True

    ws = tmp_path / "ws"
    ws.mkdir()
    store = TaskStore(root=tmp_path / "tasks")
    art = ArtifactService(root=tmp_path / "artifacts", workspace_root=ws)
    runner = MonthlyReportWorkflowRunner(task_store=store, artifact_service=art, workspace_root=ws)
    inputs = _make_inputs(tmp_path)

    # B4: 先跑到 compute_diff 完成（全部大区=+40），再追加“只算华东区”，重跑时复用前两步并重算差额（华东=+45）
    task, _ = runner.create_task(user_id="u1", session_id="s1", goal="对比两份月报")
    r_mid = runner.run_task(task_id=task.task_id, user_id="u1", inputs=inputs, stop_after_step="compute_diff")
    assert r_mid.total_diff == 40.0

    store.submit_instruction(
        task.task_id,
        user_id="u1",
        client_request_id="amend-east",
        kind="amend",
        content="只算华东区",
        invalidated_step_ids=["compute_diff"],
    )
    r_east = runner.run_task(task_id=task.task_id, user_id="u1", inputs=inputs, worker_id="w-east")
    assert r_east.status == TASK_STATUS_COMPLETED
    assert "read_reports" in r_east.reused_steps and "align_depts" in r_east.reused_steps
    assert r_east.total_diff == 45.0  # 华东：上海 +35 + 杭州 +10 = +45（排除华北 -5）

    # B7: 故意漏掉一条结论 + 缺少 Excel -> 绝不能标记完成，必须给出缺项清单
    task_inc, _ = runner.create_task(user_id="u1", session_id="s2", goal="对比两份月报输出 Excel 和三条结论")
    r_inc = runner.run_task(
        task_id=task_inc.task_id,
        user_id="u1",
        inputs=inputs,
        omit_one_conclusion=True,
        skip_excel_generation=True,
    )
    assert r_inc.status == TASK_STATUS_FAILED
    assert len(r_inc.missing_deliverables) == 2

    # B7: 预算耗尽 -> 停止并标记失败
    task_budget, _ = runner.create_task(
        user_id="u1",
        session_id="s3",
        goal="预算受限月报任务",
        budget=TaskBudget(max_tool_calls=2),
    )
    r_budget = runner.run_task(task_id=task_budget.task_id, user_id="u1", inputs=inputs)
    assert r_budget.status == TASK_STATUS_FAILED
    assert any("预算耗尽" in item for item in r_budget.missing_deliverables)
