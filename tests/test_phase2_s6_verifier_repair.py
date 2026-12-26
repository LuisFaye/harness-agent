"""阶段 2.6（S6）验收测试：B8（漏读第 21 表补读复算、仅缺列局部重建）与 B9（连续同错提前停止、权限/外部写不自动重试）。"""

from __future__ import annotations

import io

from openpyxl import Workbook

from daily_agent.s6_verifier_repair import (
    DeliverableSnapshot,
    OUTCOME_NEEDS_USER,
    OUTCOME_PASSED,
    OUTCOME_UNVERIFIABLE,
    run_verify_and_repair,
)


def _xlsx(headers: list[str], rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "汇总"
    ws.append(headers)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def test_b8_missing_sheet_21_backfills_and_recomputes_and_missing_column_rebuilds_only_table():
    """B8：漏读第 21 表 -> 补读+复算+生成新版；仅缺列 -> 只修表格不重读原数据；两版产物均保留。"""
    # 场景 1：21 表月报故意漏读 Sheet21（前 20 表合计 2000，第 21 表贡献 210，正确总计 2210）
    all_sheets = [f"Sheet{i}" for i in range(1, 22)]
    v1_missing_sheet = DeliverableSnapshot(
        version=1,
        excel_bytes=_xlsx(["部门", "金额"], [["前20表合计", 2000]]),
        filename="report_v1.xlsx",
        total_sheets=21,
        read_sheets=all_sheets[:20],
        unread_sheets=["Sheet21"],
        computed_total=2000.0,
        expected_total=2210.0,
        required_headers=["部门", "金额"],
    )

    repair_log_1: list[tuple[str, ...]] = []

    def _repair_missing_sheet(snap: DeliverableSnapshot, steps: tuple[str, ...]) -> DeliverableSnapshot:
        repair_log_1.append(steps)
        # 仅补读缺失的 Sheet21，不重复读取前 20 表
        added = 210.0 if "Sheet21" in snap.unread_sheets else 0.0
        new_total = snap.computed_total + added
        return DeliverableSnapshot(
            version=snap.version + 1,
            excel_bytes=_xlsx(["部门", "金额"], [["全部21表合计", new_total]]),
            filename="report_v2.xlsx",
            total_sheets=21,
            read_sheets=all_sheets,
            unread_sheets=[],
            computed_total=new_total,
            expected_total=2210.0,
            required_headers=["部门", "金额"],
        )

    res_sheet = run_verify_and_repair(initial_snapshot=v1_missing_sheet, repair_fn=_repair_missing_sheet)
    assert res_sheet.passed is True
    assert res_sheet.repair_attempts == 1
    assert "read_missing_sheets" in res_sheet.executed_repair_steps
    assert "recompute_total" in res_sheet.executed_repair_steps
    assert "rebuild_excel" in res_sheet.executed_repair_steps
    assert len(res_sheet.versions) == 2  # 保留 v1 与 v2 两版产物及复验依据
    assert res_sheet.versions[0]["verification"]["overall_outcome"] == "repairable"
    assert res_sheet.versions[1]["verification"]["overall_outcome"] == OUTCOME_PASSED

    # 场景 2：输入完整、合计正确，但表格缺“差额”列 -> 仅重做 rebuild_excel，绝不触发 read_missing_sheets / recompute_total
    v1_missing_col = DeliverableSnapshot(
        version=1,
        excel_bytes=_xlsx(["部门", "10月", "11月"], [["华东", 100, 135]]),
        filename="diff_v1.xlsx",
        total_sheets=2,
        read_sheets=["10月", "11月"],
        unread_sheets=[],
        computed_total=35.0,
        expected_total=35.0,
        required_headers=["部门", "10月", "11月", "差额"],
    )

    def _repair_column_only(snap: DeliverableSnapshot, steps: tuple[str, ...]) -> DeliverableSnapshot:
        assert steps == ("rebuild_excel",)
        return DeliverableSnapshot(
            version=snap.version + 1,
            excel_bytes=_xlsx(["部门", "10月", "11月", "差额"], [["华东", 100, 135, 35]]),
            filename="diff_v2.xlsx",
            total_sheets=2,
            read_sheets=snap.read_sheets,
            unread_sheets=[],
            computed_total=35.0,
            expected_total=35.0,
            required_headers=["部门", "10月", "11月", "差额"],
        )

    res_col = run_verify_and_repair(initial_snapshot=v1_missing_col, repair_fn=_repair_column_only)
    assert res_col.passed is True
    assert res_col.executed_repair_steps == ["rebuild_excel"]
    assert len(res_col.versions) == 2

    # 仅验收模式对照：未开启修复时停留在 incomplete 且 0 次修复调用
    verify_only = run_verify_and_repair(initial_snapshot=v1_missing_col, repair_fn=_repair_column_only, enable_repair=False)
    assert verify_only.passed is False
    assert verify_only.repair_attempts == 0


def test_b9_identical_repeated_failure_stops_early_and_permission_or_external_never_auto_retry():
    """B9：连续相同失败无进展提前停止；权限不足与不可核实外部写操作绝不自动重试。"""
    # 1) 连续相同校验失败（修复器无进展）-> 修复 1 次后发现相同失败签名立即提前停止（不白跑第 2 次）
    broken = DeliverableSnapshot(
        version=1,
        excel_bytes=_xlsx(["部门"], [["华东"]]),
        filename="stuck_v1.xlsx",
        total_sheets=1,
        read_sheets=["Sheet1"],
        unread_sheets=[],
        computed_total=100.0,
        required_headers=["部门", "差额"],
    )
    calls = {"n": 0}

    def _no_progress_repair(snap: DeliverableSnapshot, steps: tuple[str, ...]) -> DeliverableSnapshot:
        calls["n"] += 1
        return DeliverableSnapshot(
            version=snap.version + 1,
            excel_bytes=snap.excel_bytes,
            filename=f"stuck_v{snap.version + 1}.xlsx",
            total_sheets=1,
            read_sheets=["Sheet1"],
            unread_sheets=[],
            computed_total=100.0,
            required_headers=["部门", "差额"],
        )

    res_stuck = run_verify_and_repair(initial_snapshot=broken, repair_fn=_no_progress_repair, max_repairs=2)
    assert res_stuck.passed is False
    assert res_stuck.repair_attempts == 1
    assert "无新进展" in res_stuck.stopped_reason

    # 2) 权限不足 -> 0 次自动重试，直接进入 needs_user_decision
    perm_calls = {"n": 0}
    perm_snap = DeliverableSnapshot(
        version=1,
        excel_bytes=_xlsx(["部门", "差额"], [["华东", 35]]),
        filename="perm.xlsx",
        total_sheets=1,
        read_sheets=["Sheet1"],
        unread_sheets=[],
        computed_total=35.0,
        permission_missing="finance_sheet_read",
    )
    res_perm = run_verify_and_repair(
        initial_snapshot=perm_snap,
        repair_fn=lambda s, st: (perm_calls.__setitem__("n", perm_calls["n"] + 1) or s),
    )
    assert res_perm.passed is False
    assert res_perm.final_status == OUTCOME_NEEDS_USER
    assert perm_calls["n"] == 0

    # 3) 外部写操作无法核实 -> 0 次自动重试，直接进入 unverifiable
    ext_calls = {"n": 0}
    ext_snap = DeliverableSnapshot(
        version=1,
        excel_bytes=_xlsx(["部门", "差额"], [["华东", 35]]),
        filename="ext.xlsx",
        total_sheets=1,
        read_sheets=["Sheet1"],
        unread_sheets=[],
        computed_total=35.0,
        unverifiable_external_write="send_email_op_99",
    )
    res_ext = run_verify_and_repair(
        initial_snapshot=ext_snap,
        repair_fn=lambda s, st: (ext_calls.__setitem__("n", ext_calls["n"] + 1) or s),
    )
    assert res_ext.passed is False
    assert res_ext.final_status == OUTCOME_UNVERIFIABLE
    assert ext_calls["n"] == 0
