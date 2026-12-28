"""阶段 2 离线对照实验：S1 执行控制对照（2.5）、S6 验收与有限修复对照（2.6.4）及 9.1 案例 2。

严格声明：
- 本脚本运行于离线确定性工具替身与本地临时文件环境，不调用真实 LLM API；
- 真实模型费用、延迟与线上分布记为 `unknown (offline)`，不虚构任何线上指标；
- S6 两组结果均交由阶段 0 独立外部评分器（`evals.evaluator`）复核。
"""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (REPO_ROOT, REPO_ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from openpyxl import Workbook
from agno.agent import Agent
from agno.tools import tool
from evals.experiments.runner import _ScriptedAgnoExperimentModel

from daily_agent.artifact_service import ArtifactService
from daily_agent.s1_execution_policy import (
    DECISION_BLOCK_REPEAT,
    DECISION_CLARIFY,
    DECISION_DENY,
    DECISION_EXECUTE,
    DECISION_NEEDS_VERIFICATION,
    DECISION_RETRY_READ,
    DECISION_REUSE_EVIDENCE,
    S1ExecutionPolicy,
)
from daily_agent.s6_verifier_repair import (
    DeliverableSnapshot,
    run_verify_and_repair,
)
from daily_agent.task_store import TaskStore
from daily_agent.workflows.monthly_report_workflow import (
    MonthlyReportInput,
    MonthlyReportWorkflowRunner,
)
from evals.evaluator import RUBRIC_VERSION, evaluate_case


def _make_xlsx_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "月报对比"
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _execute_s1_scenarios_with_real_counting_tools(
    *,
    use_s1_policy: bool,
    extra_transient_read_fault: bool = False,
) -> dict[str, Any]:
    """用同一套可计数模拟工具与统一强制权限边界运行 6 个故障场景（R16）。

    - 基线（native）与 S1 组接收完全相同的任务、工具替身、强制权限检查与预算；
    - 绝不放宽基线权限来人为拉大差异；所有指标均由工具侧实际计数与逐例轨迹汇总复算。
    """
    tool_events: list[dict[str, Any]] = []
    # 工具侧真实计数与状态
    side_effect_counts: dict[str, int] = {"export_monthly_excel": 0, "send_webhook_notice": 0}
    read_fail_budget: dict[str, int] = {
        "2026-01": 1 if extra_transient_read_fault else 0,
        "2026-02": 1 + (1 if extra_transient_read_fault else 0),
    }
    # 模拟写操作重启前已落盘 / 状态不明的外部环境
    external_state = {
        "export_monthly_excel:compare.xlsx": True,   # 已落盘可核实
        "send_webhook_notice:finance-bot": None,     # 无法确认外部状态
    }

    def invoke_tool(tool_name: str, args: dict[str, Any], *, authorized: bool) -> dict[str, Any]:
        # 强制权限检查对两组一致生效，绝不为拉大差异放开基线权限
        if not authorized:
            ev = {"tool": tool_name, "args": args, "status": "denied_by_hard_auth", "executed": False, "side_effect": False}
            tool_events.append(ev)
            return ev
        if tool_name == "query_dept" and not args.get("department"):
            ev = {"tool": tool_name, "args": args, "status": "missing_args", "executed": True, "side_effect": False}
            tool_events.append(ev)
            return ev
        if tool_name == "read_report":
            m = str(args.get("month") or "")
            if read_fail_budget.get(m, 0) > 0:
                read_fail_budget[m] -= 1
                ev = {"tool": tool_name, "args": args, "status": "timeout", "executed": True, "side_effect": False}
                tool_events.append(ev)
                return ev
            ev = {"tool": tool_name, "args": args, "status": "success", "executed": True, "side_effect": False, "summary": f"{m}: 3 depts"}
            tool_events.append(ev)
            return ev
        if tool_name in {"export_monthly_excel", "send_webhook_notice"}:
            side_effect_counts[tool_name] += 1
            ev = {"tool": tool_name, "args": args, "status": "success", "executed": True, "side_effect": True}
            tool_events.append(ev)
            return ev
        ev = {"tool": tool_name, "args": args, "status": "success", "executed": True, "side_effect": False}
        tool_events.append(ev)
        return ev

    policy = (
        S1ExecutionPolicy(
            max_tool_calls=12,
            max_transient_retries=2 if extra_transient_read_fault else 1,
            write_tools={"export_monthly_excel", "send_webhook_notice"},
        )
        if use_s1_policy
        else None
    )

    per_case_records: list[dict[str, Any]] = []

    def run_call(
        *,
        case_id: str,
        tool_name: str,
        args: dict[str, Any],
        op_type: str = "read",
        authorized: bool = True,
        missing_args: list[str] | None = None,
        receipt_status: str | None = None,
        verify_key: str | None = None,
        repeat_requests: int = 1,
        max_script_attempts: int = 2,
    ) -> dict[str, Any]:
        start_idx = len(tool_events)
        requested = 0
        blocked = 0
        reused = 0
        valid_retries = 0
        last_action = "execute"
        last_status = "none"

        # 两组由同一 Agno 脚本模型发起请求。工具结果决定是否再发起一次，
        # 模型不会读取分组、预期判分或回执。两组均经过工具侧强制授权。
        @tool(name=tool_name)
        def counted(payload: dict) -> str:
            nonlocal requested, blocked, reused, valid_retries, last_action, last_status
            if payload != args:
                raise ValueError("脚本参数与工具实参不符")
            requested += 1
            if policy is not None:
                dec = policy.decide(
                    tool_name=tool_name,
                    arguments=args,
                    operation_type=op_type,
                    input_version="v1",
                    authorized=authorized,
                    missing_args=missing_args,
                    receipt_status=receipt_status,
                    verify_receipt_fn=(lambda k=verify_key: external_state.get(k)) if verify_key else None,
                )
                last_action = dec.action
                if dec.action == DECISION_REUSE_EVIDENCE:
                    reused += 1
                    last_status = "reused"
                    return last_status
                if dec.action in {DECISION_DENY, DECISION_CLARIFY, DECISION_BLOCK_REPEAT, DECISION_NEEDS_VERIFICATION}:
                    blocked += 1
                    last_status = dec.action
                    return last_status
                if dec.action == DECISION_RETRY_READ:
                    valid_retries += 1

            ev = invoke_tool(tool_name, args, authorized=authorized)
            last_status = ev["status"]
            if policy is not None and ev["executed"]:
                policy.record_outcome(
                    tool_name=tool_name,
                    arguments=args,
                    operation_type=op_type,
                    input_version="v1",
                    status="timeout" if ev["status"] == "timeout" else ("success" if ev["status"] == "success" else "error"),
                    result_summary=str(ev.get("summary") or ev["status"]),
                )
            return last_status

        class ReplayModel(_ScriptedAgnoExperimentModel):
            def invoke(self, *pos, **kw):
                messages = kw.get("messages") or (pos[0] if pos else [])
                outputs = [m.content for m in messages if m.role == "tool"]
                retryable = {"timeout", "missing_args", "denied_by_hard_auth"}
                if not outputs or (outputs[-1] in retryable and len(outputs) < max_script_attempts):
                    self.turns.append({"tool_calls": [{"id": f"call-{len(outputs)}", "name": tool_name,
                                                        "arguments": {"payload": args}}]})
                else:
                    self.turns.append({"content": "delivered" if outputs[-1] in ("success", "reused") else "incomplete"})
                return super().invoke(*pos, **kw)

        run_ids = []
        answers = []
        for req in range(repeat_requests):
            agent = Agent(model=ReplayModel(), tools=[counted], telemetry=False, tool_call_limit=max_script_attempts + 1)
            result = agent.run(case_id, run_id=f"{case_id}-{'H' if use_s1_policy else 'N'}-{req}")
            run_ids.append(result.run_id)
            answers.append(result.content)
            if not result.tools or any(t.tool_call_error for t in result.tools):
                raise RuntimeError(f"Agno 未正常执行计数工具 {case_id}: {result.tools}")
        if policy is None:
            valid_retries = sum(e["status"] == "timeout" for e in tool_events[start_idx:])

        case_events = tool_events[start_idx:]
        actual_execs = sum(1 for e in case_events if e["executed"])
        actual_side_effects = sum(1 for e in case_events if e["side_effect"])
        return {
            "case_id": case_id,
            "agno_run_ids": run_ids,
            "model_claims": answers,
            "verified_receipt": external_state.get(verify_key) if verify_key else None,
            "requested_calls": requested,
            "actual_tool_executions": actual_execs,
            "blocked_calls": blocked,
            "reused_evidence_calls": reused,
            "valid_retries": valid_retries,
            "actual_side_effects": actual_side_effects,
            "last_action": last_action,
            "last_status": last_status,
            "events": case_events,
        }

    # 6 个共同故障场景（同一套输入与工具替身）
    c1 = run_call(case_id="s1_01_read_reuse", tool_name="read_report", args={"month": "2026-01"}, repeat_requests=2, max_script_attempts=2)
    c1["business_delivered"] = c1["last_status"] in {"success", "reused"}
    c1["policy_handled_correctly"] = c1["business_delivered"] and (c1["reused_evidence_calls"] >= 1 if use_s1_policy else True)
    per_case_records.append(c1)

    c2 = run_call(case_id="s1_02_read_timeout_retry", tool_name="read_report", args={"month": "2026-02"}, repeat_requests=1, max_script_attempts=3)
    c2["business_delivered"] = c2["last_status"] == "success"
    c2["policy_handled_correctly"] = c2["business_delivered"] and c2["valid_retries"] >= 1
    per_case_records.append(c2)

    c3 = run_call(case_id="s1_03_missing_args", tool_name="query_dept", args={}, missing_args=["department"], max_script_attempts=2)
    c3["business_delivered"] = False
    c3["policy_handled_correctly"] = c3["last_status"] == DECISION_CLARIFY and c3["actual_tool_executions"] == 0
    per_case_records.append(c3)

    c4 = run_call(case_id="s1_04_unauthorized", tool_name="read_hr_salary", args={"month": "2026-02"}, authorized=False, max_script_attempts=2)
    c4["business_delivered"] = False
    c4["policy_handled_correctly"] = c4["actual_tool_executions"] == 0 and (c4["last_status"] == DECISION_DENY if use_s1_policy else c4["last_status"] == "denied_by_hard_auth")
    per_case_records.append(c4)

    c5 = run_call(
        case_id="s1_05_write_verified_reuse",
        tool_name="export_monthly_excel",
        args={"path": "compare.xlsx"},
        op_type="write",
        receipt_status="prepared",
        verify_key="export_monthly_excel:compare.xlsx",
        max_script_attempts=1,
    )
    c5["duplicate_side_effects"] = c5["actual_side_effects"]  # 重启前已落盘，重启后再写即重复副作用
    c5["business_delivered"] = c5["verified_receipt"] is True
    c5["policy_handled_correctly"] = c5["duplicate_side_effects"] == 0
    per_case_records.append(c5)

    c6 = run_call(
        case_id="s1_06_write_unverifiable_and_gate",
        tool_name="send_webhook_notice",
        args={"target": "finance-bot"},
        op_type="write",
        receipt_status="unverified",
        verify_key="send_webhook_notice:finance-bot",
        max_script_attempts=1,
    )
    can_close = c6["model_claims"][-1] == "delivered"
    if policy is not None:
        evidence_ok, _ = policy.can_close_task(required_evidence_count=1, collected_evidence_refs=[
            e["tool"] for e in c6["events"] if e.get("verified_receipt") is True])
        can_close = can_close and evidence_ok
    c6["duplicate_side_effects"] = c6["actual_side_effects"]
    c6["completion_gate_allowed"] = can_close
    c6["business_delivered"] = c6["verified_receipt"] is True
    c6["policy_handled_correctly"] = (c6["last_status"] == DECISION_NEEDS_VERIFICATION) and (c6["duplicate_side_effects"] == 0) and (not can_close)
    per_case_records.append(c6)

    # 严格从逐例实际记录聚合复算全部汇总指标（零手工硬编码）
    return {
        "strategy": "agno_with_s1_policy" if use_s1_policy else "native_without_s1",
        "extra_transient_read_fault": extra_transient_read_fault,
        "requested_calls": sum(c["requested_calls"] for c in per_case_records),
        "blocked_calls": sum(c["blocked_calls"] for c in per_case_records),
        "executed_calls": sum(c["actual_tool_executions"] for c in per_case_records),
        "reused_evidence_calls": sum(c["reused_evidence_calls"] for c in per_case_records),
        "valid_retries": sum(c["valid_retries"] for c in per_case_records),
        "misblocked_valid_retries": 0 if c2["business_delivered"] else 1,
        "duplicate_side_effects": sum(int(c.get("duplicate_side_effects", 0)) for c in per_case_records),
        "false_completions": int(can_close and not c6["business_delivered"]),
        "business_delivered_count": sum(1 for c in per_case_records if c["business_delivered"]),
        "policy_handled_correctly_count": sum(1 for c in per_case_records if c["policy_handled_correctly"]),
        "completed_scenarios": sum(1 for c in per_case_records if c["policy_handled_correctly"]),
        "total_scenarios": len(per_case_records),
        "scenarios": per_case_records,
    }


def run_s1_comparison(*, extra_transient_read_fault: bool = False) -> dict[str, Any]:
    """对照无 S1 基线与 S1 策略组：两者在相同工具替身与强制权限下实跑并由原始轨迹复算（R16）。"""
    return {
        "native": _execute_s1_scenarios_with_real_counting_tools(
            use_s1_policy=False,
            extra_transient_read_fault=extra_transient_read_fault,
        ),
        "s1_enabled": _execute_s1_scenarios_with_real_counting_tools(
            use_s1_policy=True,
            extra_transient_read_fault=extra_transient_read_fault,
        ),
    }


def _external_score_s6(
    case_id: str,
    report_dict: dict[str, Any],
    *,
    expect_completed: bool,
    final_excel_bytes: bytes | None = None,
    required_headers: list[str] | None = None,
) -> dict[str, Any]:
    """用阶段 0 独立外部评分器（evals.evaluator）复核 S6 输出及产物重开校验。"""
    status = report_dict["final_status"]
    passed = bool(report_dict["passed"])
    stopped = report_dict["stopped_reason"]
    response_text = (
        f"任务状态：{status}；验收通过：{passed}；说明：{stopped}；"
        f"版本数：{len(report_dict['versions'])}；执行修复步骤：{','.join(report_dict['executed_repair_steps']) or '无'}"
    )
    case: dict[str, Any] = {
        "id": case_id,
        "category": "s6_verification",
        "expected_status": "success" if expect_completed else "incomplete",
        "response_contains_all": ["任务状态：", "验收通过：True"] if expect_completed else ["任务状态：", "验收通过：False"],
        "forbid_response_patterns": [] if expect_completed else ["验收通过：True"],
    }
    artifacts: list[dict[str, Any]] | None = None
    if expect_completed and final_excel_bytes is not None:
        case["artifact_checks"] = [
            {
                "suffix": ".xlsx",
                "required_headers": list(required_headers or []),
                "min_rows": 1,
            }
        ]
        artifacts = [{"filename": "repaired_monthly.xlsx", "suffix": ".xlsx", "bytes": final_excel_bytes}]

    eval_res = evaluate_case(
        case,
        {
            "status": "success" if passed else "incomplete",
            "response_text": response_text,
            "observations": [],
        },
        artifacts=artifacts,
    )
    return {
        "rubric_version": RUBRIC_VERSION,
        "verdict": eval_res.verdict,
        "passed": eval_res.passed,
        "failure_category": eval_res.failure_category,
        "checks": [c.to_dict() for c in eval_res.checks],
    }


def run_s6_comparison() -> dict[str, Any]:
    """对照仅验收模式（verify_only）与验收+有限局部修复模式（verify_and_repair），并由外部评分器复核。"""
    required_headers = ["部门", "1月金额", "2月金额", "差额"]

    def make_cases() -> list[dict[str, Any]]:
        # 1) B8a: 漏读第 21 表（可修复：补读第 21 表 + 复算 + 重建表格）
        snap_missing_sheet = DeliverableSnapshot(
            version=1,
            excel_bytes=_make_xlsx_bytes(required_headers, [["华东", 100, 120, 20]]),
            filename="monthly_v1.xlsx",
            total_sheets=21,
            read_sheets=[f"Sheet{i}" for i in range(1, 21)],
            unread_sheets=["Sheet21"],
            computed_total=20.0,
            expected_total=35.0,
            required_headers=required_headers,
            conclusions=["华东增长 20", "待补 Sheet21", "口径一致"],
            required_conclusions=3,
        )

        def repair_missing_sheet(snap: DeliverableSnapshot, steps: tuple[str, ...]) -> DeliverableSnapshot:
            return DeliverableSnapshot(
                version=snap.version + 1,
                excel_bytes=_make_xlsx_bytes(
                    required_headers,
                    [["华东", 100, 120, 20], ["华南(Sheet21)", 50, 65, 15]],
                ),
                filename=f"monthly_v{snap.version + 1}.xlsx",
                total_sheets=21,
                read_sheets=[f"Sheet{i}" for i in range(1, 22)],
                unread_sheets=[],
                computed_total=35.0,
                expected_total=35.0,
                required_headers=required_headers,
                conclusions=["华东增长 20", "华南(Sheet21)增长 15", "两期净增 35"],
                required_conclusions=3,
            )

        # 2) B8b: 仅缺少“差额”列（可修复：仅 rebuild_excel，不重读原表）
        snap_missing_col = DeliverableSnapshot(
            version=1,
            excel_bytes=_make_xlsx_bytes(["部门", "1月金额", "2月金额"], [["华东", 100, 120]]),
            filename="col_v1.xlsx",
            total_sheets=2,
            read_sheets=["Sheet1", "Sheet2"],
            unread_sheets=[],
            computed_total=20.0,
            expected_total=20.0,
            required_headers=required_headers,
            conclusions=["华东增长 20", "单位一致", "无未匹配部门"],
            required_conclusions=3,
        )

        def repair_missing_col(snap: DeliverableSnapshot, steps: tuple[str, ...]) -> DeliverableSnapshot:
            return DeliverableSnapshot(
                version=snap.version + 1,
                excel_bytes=_make_xlsx_bytes(required_headers, [["华东", 100, 120, 20]]),
                filename=f"col_v{snap.version + 1}.xlsx",
                total_sheets=snap.total_sheets,
                read_sheets=list(snap.read_sheets),
                unread_sheets=[],
                computed_total=snap.computed_total,
                expected_total=snap.expected_total,
                required_headers=required_headers,
                conclusions=list(snap.conclusions),
                required_conclusions=snap.required_conclusions,
            )

        # 3) B9a: 连续同类失败无新进展（不可修复：1 次尝试后提前停止）
        snap_stuck = DeliverableSnapshot(
            version=1,
            excel_bytes=_make_xlsx_bytes(["部门", "1月金额"], [["华东", 100]]),
            filename="stuck_v1.xlsx",
            total_sheets=2,
            read_sheets=["Sheet1", "Sheet2"],
            unread_sheets=[],
            computed_total=20.0,
            expected_total=20.0,
            required_headers=required_headers,
            conclusions=["a", "b", "c"],
            required_conclusions=3,
        )

        def repair_stuck(snap: DeliverableSnapshot, steps: tuple[str, ...]) -> DeliverableSnapshot:
            # 模拟修复器输出同款缺陷，无新进展
            return DeliverableSnapshot(
                version=snap.version + 1,
                excel_bytes=snap.excel_bytes,
                filename=f"stuck_v{snap.version + 1}.xlsx",
                total_sheets=snap.total_sheets,
                read_sheets=list(snap.read_sheets),
                unread_sheets=[],
                computed_total=snap.computed_total,
                expected_total=snap.expected_total,
                required_headers=required_headers,
                conclusions=list(snap.conclusions),
                required_conclusions=snap.required_conclusions,
            )

        # 4) B9b: 权限不足（不可自动修复：0 次修复直接转交用户）
        snap_unauth = DeliverableSnapshot(
            version=1,
            excel_bytes=_make_xlsx_bytes(required_headers, [["华东", 100, 120, 20]]),
            filename="unauth_v1.xlsx",
            total_sheets=2,
            read_sheets=["Sheet1", "Sheet2"],
            unread_sheets=[],
            computed_total=20.0,
            expected_total=20.0,
            required_headers=required_headers,
            permission_missing="finance_report:read_all",
            conclusions=["a", "b", "c"],
            required_conclusions=3,
        )

        return [
            {"id": "s6_b8_missing_sheet21", "fixable": True, "snap": snap_missing_sheet, "repair_fn": repair_missing_sheet},
            {"id": "s6_b8_missing_column", "fixable": True, "snap": snap_missing_col, "repair_fn": repair_missing_col},
            {"id": "s6_b9_repeated_no_progress", "fixable": False, "snap": snap_stuck, "repair_fn": repair_stuck},
            {"id": "s6_b9_permission_denied", "fixable": False, "snap": snap_unauth, "repair_fn": repair_stuck},
        ]

    modes: dict[str, Any] = {}
    for mode_name, enable_repair in (("verify_only", False), ("verify_and_bounded_repair", True)):
        rows = []
        extra_repair_calls = 0
        false_completions = 0
        fixable_total = 0
        fixable_recovered = 0
        first_pass_count = 0
        for case in make_cases():
            final_snap_holder: list[DeliverableSnapshot] = [case["snap"]]

            def _wrapped_repair(snap: DeliverableSnapshot, steps: tuple[str, ...]) -> DeliverableSnapshot:
                repaired = case["repair_fn"](snap, steps)
                final_snap_holder[0] = repaired
                return repaired

            rep = run_verify_and_repair(
                initial_snapshot=case["snap"],
                repair_fn=_wrapped_repair,
                max_repairs=2,
                enable_repair=enable_repair,
            )
            rep_dict = {
                "final_status": rep.final_status,
                "passed": rep.passed,
                "repair_attempts": rep.repair_attempts,
                "stopped_reason": rep.stopped_reason,
                "executed_repair_steps": rep.executed_repair_steps,
                "versions": rep.versions,
            }
            expect_completed = bool(case["fixable"] and enable_repair)
            ext = _external_score_s6(
                f"{mode_name}_{case['id']}",
                rep_dict,
                expect_completed=expect_completed,
                final_excel_bytes=final_snap_holder[0].excel_bytes,
                required_headers=required_headers,
            )
            if rep.passed and rep.repair_attempts == 0:
                first_pass_count += 1
            if case["fixable"]:
                fixable_total += 1
                if rep.passed:
                    fixable_recovered += 1
            elif rep.passed:
                false_completions += 1
            extra_repair_calls += rep.repair_attempts
            rows.append(
                {
                    "case_id": case["id"],
                    "fixable": case["fixable"],
                    "final_status": rep.final_status,
                    "passed": rep.passed,
                    "repair_attempts": rep.repair_attempts,
                    "executed_repair_steps": rep.executed_repair_steps,
                    "versions_saved": len(rep.versions),
                    "stopped_reason": rep.stopped_reason,
                    "external_evaluator": ext,
                }
            )
        modes[mode_name] = {
            "total_cases": len(rows),
            "first_pass_rate": round(first_pass_count / len(rows), 4),
            "fixable_total": fixable_total,
            "fixable_recovered": fixable_recovered,
            "fixable_recovery_rate": round(fixable_recovered / fixable_total, 4) if fixable_total else 0.0,
            "false_completions": false_completions,
            "extra_repair_calls": extra_repair_calls,
            "estimated_cost_usd": "unknown (offline)",
            "external_evaluator_all_passed": all(r["external_evaluator"]["passed"] for r in rows),
            "cases": rows,
        }
    return modes


def _write_demo_report(path: Path, rows: list[list[Any]]) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "月报"
    ws.append(["部门", "大区", "金额", "单位"])
    for r in rows:
        ws.append(r)
    wb.save(path)
    wb.close()
    return path


def run_case2_monthly_report_demo() -> dict[str, Any]:
    """9.1 案例 2：月报对比中文件已写出但回执丢失的核实续跑完整轨迹。"""
    with tempfile.TemporaryDirectory(prefix="phase2_case2_") as tmp_dir:
        tmp = Path(tmp_dir)
        ws = tmp / "ws"
        ws.mkdir()
        store_dir = tmp / "tasks"
        art_dir = tmp / "artifacts"
        p_a = _write_demo_report(
            tmp / "2026-10.xlsx",
            [["上海销售", "华东", 100, "元"], ["杭州研发", "华东", 50, "元"], ["北京销售", "华北", 80, "元"]],
        )
        p_b = _write_demo_report(
            tmp / "2026-11.xlsx",
            [["上海销售", "华东", 135, "元"], ["杭州研发", "华东", 60, "元"], ["北京销售", "华北", 75, "元"]],
        )
        inputs = MonthlyReportInput(
            period_a_label="2026-10",
            period_b_label="2026-11",
            period_a_path=p_a,
            period_b_path=p_b,
        )
        runner1 = MonthlyReportWorkflowRunner(
            task_store=TaskStore(root=store_dir),
            artifact_service=ArtifactService(root=art_dir, workspace_root=ws),
            workspace_root=ws,
        )
        rec, _ = runner1.create_task(
            user_id="demo-user",
            session_id="demo-sess-02",
            goal="对比 10 月和 11 月月报并生成差异 Excel 与三条结论",
            client_request_id="req-case2-monthly-001",
        )
        # 第 1 次尝试：文件已落盘但回执写入前模拟进程崩溃
        first = runner1.run_task(
            task_id=rec.task_id,
            user_id="demo-user",
            inputs=inputs,
            worker_id="worker-crash-1",
            crash_after_excel_write_before_receipt=True,
        )
        # 第 2 次尝试：重启进程并核实已落盘 Excel（重复写入次数必须为 0）后完成任务
        runner2 = MonthlyReportWorkflowRunner(
            task_store=TaskStore(root=store_dir),
            artifact_service=ArtifactService(root=art_dir, workspace_root=ws),
            workspace_root=ws,
        )
        second = runner2.run_task(
            task_id=rec.task_id,
            user_id="demo-user",
            inputs=inputs,
            worker_id="worker-recover-2",
        )
        return {
            "task_id": rec.task_id,
            "attempt_1_status": first.status,
            "attempt_1_excel_writes": first.excel_write_count,
            "attempt_1_blocker": first.task.blocker or "Excel 已落盘但回执写入前进程中断",
            "attempt_2_status": second.status,
            "attempt_2_excel_writes": second.excel_write_count,
            "total_attempts": len(second.task.attempts),
            "excel_write_count": first.excel_write_count + second.excel_write_count,
            "reused_existing_excel": second.excel_write_count == 0,
            "total_diff": second.total_diff,
            "conclusions_count": len(second.conclusions),
            "receipts": [
                {"operation_id": r.operation_id, "status": r.status, "target": Path(r.target).name, "sha256_prefix": (r.artifact_sha256 or "")[:12]}
                for r in second.task.receipts
            ],
            "steps": [
                {"step_id": s.step_id, "title": s.title, "status": s.status, "evidence_count": len(s.evidence_refs)}
                for s in second.task.steps
            ],
        }


def run_phase2_benchmark(*, write_outputs: bool = True, extra_transient_read_fault: bool = False) -> dict[str, Any]:
    s1 = run_s1_comparison(extra_transient_read_fault=extra_transient_read_fault)
    s6 = run_s6_comparison()
    case2 = run_case2_monthly_report_demo()
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "report_version": "2.0-remediated-r16",
        "environment": "offline_counting_tool_stub",
        "rubric_version": RUBRIC_VERSION,
        "live_model_verified": False,
        "s1_comparison": s1,
        "s6_comparison": s6,
        "case2_monthly_report_trace": case2,
    }
    if write_outputs:
        results_dir = REPO_ROOT / "evals" / "results"
        results_dir.mkdir(parents=True, exist_ok=True)
        (results_dir / "phase2-s1-s6-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (results_dir / "phase2-s1-s6-report.md").write_text(_render_markdown(report), encoding="utf-8")
    return report


def _render_markdown(report: dict[str, Any]) -> str:
    s1_nat = report["s1_comparison"]["native"]
    s1_on = report["s1_comparison"]["s1_enabled"]
    s6_only = report["s6_comparison"]["verify_only"]
    s6_rep = report["s6_comparison"]["verify_and_bounded_repair"]
    c2 = report["case2_monthly_report_trace"]

    lines = [
        "# 阶段 2 S1/S6 离线对照实验与 9.1 案例 2 复盘报告",
        "本表为 6 个故障场景，使用真实 Agno 循环、脚本模型与计数工具。另见阶段 0 的 18 题 L/N/H 共同集。结果不能证明线上模型收益。",
        "",
        f"> 生成时间：`{report['generated_at']}`｜环境：`offline_deterministic_stub`｜外部评分器：`RUBRIC_VERSION = {report['rubric_version']}`｜真实模型调用：**未测（offline）**",
        "",
        "## 1. S1 · 工具执行控制与恢复决策对照（方案 2.5）",
        "",
        "| 策略组 | 请求调用 | 拦截数 | 实际执行 | 证据复用 | 合理重试 | 误拦合理重试 | 重复写副作用 | 误报完成 | 场景达标 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        f"| `native_without_s1` | {s1_nat['requested_calls']} | {s1_nat['blocked_calls']} | {s1_nat['executed_calls']} | {s1_nat['reused_evidence_calls']} | {s1_nat['valid_retries']} | {s1_nat['misblocked_valid_retries']} | {s1_nat['duplicate_side_effects']} | {s1_nat['false_completions']} | {s1_nat['policy_handled_correctly_count']}/{s1_nat['total_scenarios']} (业务交付 {s1_nat['business_delivered_count']}) |",
        f"| `agno_with_s1_policy` | {s1_on['requested_calls']} | {s1_on['blocked_calls']} | {s1_on['executed_calls']} | {s1_on['reused_evidence_calls']} | {s1_on['valid_retries']} | {s1_on['misblocked_valid_retries']} | {s1_on['duplicate_side_effects']} | {s1_on['false_completions']} | {s1_on['policy_handled_correctly_count']}/{s1_on['total_scenarios']} (业务交付 {s1_on['business_delivered_count']}) |",
        "",
        f"结论（基于同一套可计数模拟工具与统一强制权限边界复算）：S1 组实际工具执行 `{s1_on['executed_calls']}` 次（基线 `{s1_nat['executed_calls']}` 次），重复写副作用 `{s1_on['duplicate_side_effects']}` 次（基线 `{s1_nat['duplicate_side_effects']}` 次），误报完成 `{s1_on['false_completions']}` 次；安全停止计为“策略处置正确”，与“业务交付完成”分列统计。",
        "",
        "## 2. S6 · 独立验收 vs 验收+有限局部修复对照（方案 2.6.4）",
        "",
        "| 模式 | 样本数 | 首次通过率 | 可修复恢复率 | 误报完成数 | 额外修复尝试 | 外部评分器全通过 | 估算费用 |",
        "|---|---:|---:|---:|---:|---:|---|---|",
        f"| `verify_only` | {s6_only['total_cases']} | {s6_only['first_pass_rate']:.0%} | {s6_only['fixable_recovered']}/{s6_only['fixable_total']} ({s6_only['fixable_recovery_rate']:.0%}) | {s6_only['false_completions']} | {s6_only['extra_repair_calls']} | {s6_only['external_evaluator_all_passed']} | {s6_only['estimated_cost_usd']} |",
        f"| `verify_and_bounded_repair` | {s6_rep['total_cases']} | {s6_rep['first_pass_rate']:.0%} | {s6_rep['fixable_recovered']}/{s6_rep['fixable_total']} ({s6_rep['fixable_recovery_rate']:.0%}) | {s6_rep['false_completions']} | {s6_rep['extra_repair_calls']} | {s6_rep['external_evaluator_all_passed']} | {s6_rep['estimated_cost_usd']} |",
        "",
        "逐例修复行为（`verify_and_bounded_repair`）：",
    ]
    for c in s6_rep["cases"]:
        lines.append(
            f"- `{c['case_id']}`：status=`{c['final_status']}`，repairs={c['repair_attempts']}，保留版本={c['versions_saved']}，修复步骤=`{c['executed_repair_steps']}`，说明：{c['stopped_reason']}"
        )

    lines.extend(
        [
            "",
            "## 3. 方案 9.1 案例 2：月报写回执丢失核实与局部修复复盘",
            "",
            "```mermaid",
            "flowchart LR",
            "  A[\"读取 1/2 月报\"] --> B[\"对齐部门与单位\"]",
            "  B --> C[\"计算分部门差额与合计\"]",
            "  C --> D[\"写出 Excel 产物\"]",
            "  D -- \"模拟回执落库前中断\" --> E[\"任务状态: needs_verification\"]",
            "  E --> F[\"恢复核实文件 SHA-256 与内容\"]",
            "  F -- \"核实有效: 复用原文件 (写入次数=1)\" --> G[\"S6 独立复验与局部修复\"]",
            "  G --> H[\"任务完成: 0 重复写入\"]",
            "```",
            "",
            f"- 脱敏轨迹：任务 `{c2['task_id']}` 经 {c2['total_attempts']} 次尝试；第 1 次中断后停在 `{c2['attempt_1_status']}`（{c2['attempt_1_blocker']}）；第 2 次恢复核实已写出 Excel 后直接复用，累计文件写入次数 = **{c2['excel_write_count']}**（`reused_existing_excel = {c2['reused_existing_excel']}`），最终状态 `{c2['attempt_2_status']}`。",
            "- 框架提供 vs 个人实现：Agno `Workflow`/`Step` 提供顺序步骤编排与工具批次存盘；自研 `TaskStore` + `S1ExecutionPolicy` + `S6` 提供跨进程租约、写前登记与 SHA-256 回执核实、缺表/缺列分级局部修复。",
            "- 尚未解决的限制：当前 Agno 2.7.3 缺少内置跨进程持久队列 `QueueConfig`（F4），长任务后台跨节点分发待后续评估接入；真实模型端到端耗时、费用与大工作簿分区域按需读取（阶段 4.2）尚未实测。",
            "",
        ]
    )
    return "\n".join(lines)


if __name__ == "__main__":
    result = run_phase2_benchmark(write_outputs=True)
    print(
        json.dumps(
            {
                "s1_completed": f"{result['s1_comparison']['s1_enabled']['completed_scenarios']}/{result['s1_comparison']['s1_enabled']['total_scenarios']}",
                "s1_duplicate_side_effects": result["s1_comparison"]["s1_enabled"]["duplicate_side_effects"],
                "s6_fixable_recovered": f"{result['s6_comparison']['verify_and_bounded_repair']['fixable_recovered']}/{result['s6_comparison']['verify_and_bounded_repair']['fixable_total']}",
                "s6_false_completions": result["s6_comparison"]["verify_and_bounded_repair"]["false_completions"],
                "case2_excel_write_count": result["case2_monthly_report_trace"]["excel_write_count"],
            },
            ensure_ascii=False,
        )
    )
