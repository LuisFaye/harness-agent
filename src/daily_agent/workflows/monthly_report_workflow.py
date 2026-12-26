"""阶段 2.2：基于 Agno Workflow + Step 的两份月报对比顺序任务与恢复编排。

架构边界：
- Agno Workflow + Step 负责固定步骤顺序编排与步骤间结构化输出传递；
- Harness Agent 负责任务要求、输入版本、操作回执（写前登记、重启对账防重）、
  口径修订（如“只算华东区”仅重做受影响步骤）与最终必做项验收。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
from typing import Any, Callable

from agno.workflow import Step, StepOutput, Workflow
from openpyxl import Workbook, load_workbook

from daily_agent.artifact_deliverables import run_outputs_dir
from daily_agent.artifact_service import ArtifactService
from daily_agent.artifact_validate import inspect_artifact_bytes
from daily_agent.react_text import local_response_for_simple_input
from daily_agent.task_models import (
    STEP_STATUS_COMPLETED,
    STEP_STATUS_FAILED,
    STEP_STATUS_NEEDS_VERIFICATION,
    STEP_STATUS_RUNNING,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_NEEDS_VERIFICATION,
    TaskBudget,
    TaskRecord,
    TaskStep,
)
from daily_agent.task_store import TaskStore

_COMPLEX_TASK_CUES = re.compile(
    r"(?:对比|比较|汇总|差额|生成\s*Excel|导出\s*Excel|月报|多份|两份|步骤|计划|报表|生成\s*Word|生成\s*PDF)",
    re.IGNORECASE,
)


def should_plan_complex_task(query: str) -> bool:
    """2.2.1 规划门禁：简单问候、闲聊和单步解释绝不触发任务规划（B7）。"""
    text = str(query or "").strip()
    if not text or local_response_for_simple_input(text):
        return False
    return bool(_COMPLEX_TASK_CUES.search(text))


def build_monthly_report_steps() -> list[TaskStep]:
    """生成两份月报对比任务的 4 个标准可复用步骤与验收条件。"""
    return [
        TaskStep(
            step_id="read_reports",
            title="读取两份月报",
            depends_on=[],
            acceptance_criteria=["覆盖目标月份全部待比较工作表与数据行", "记录文件版本哈希"],
        ),
        TaskStep(
            step_id="align_depts",
            title="对齐部门与金额单位",
            depends_on=["read_reports"],
            acceptance_criteria=["部门映射与单位换算一致", "未匹配项显式列出不得静默丢弃"],
        ),
        TaskStep(
            step_id="compute_diff",
            title="按口径计算差额",
            depends_on=["align_depts"],
            acceptance_criteria=["分部门差额之和等于两期合计之差", "严格遵守最新有效范围约束"],
        ),
        TaskStep(
            step_id="emit_deliverable",
            title="生成 Excel 与三条可追溯结论",
            depends_on=["compute_diff"],
            acceptance_criteria=["Excel 下载重开通过且含必需列", "三条结论与结果表数值一致"],
        ),
    ]


@dataclass
class MonthlyReportInput:
    """两份月报的输入源（支持真实 Excel 路径或确定性模拟工作簿数据）。"""

    period_a_label: str
    period_b_label: str
    period_a_path: Path
    period_b_path: Path
    region_filter: str | None = None
    required_conclusions: int = 3
    require_excel: bool = True
    external_publish_callback: Callable[[str], str] | None = None
    external_verify_callback: Callable[[str], bool | None] | None = None


@dataclass
class MonthlyReportRunResult:
    task: TaskRecord
    status: str
    excel_artifact_id: str | None = None
    excel_path: Path | None = None
    conclusions: list[str] = field(default_factory=list)
    diffs: dict[str, float] = field(default_factory=dict)
    total_diff: float = 0.0
    unmatched_rows: list[str] = field(default_factory=list)
    missing_deliverables: list[str] = field(default_factory=list)
    reused_steps: list[str] = field(default_factory=list)
    executed_steps: list[str] = field(default_factory=list)
    excel_write_count: int = 0
    external_write_count: int = 0


class MonthlyReportWorkflowRunner:
    """用 Agno Workflow 驱动月报 4 步流程，结合 TaskStore 实现中断续跑、回执核实与口径修订。"""

    def __init__(
        self,
        *,
        task_store: TaskStore,
        artifact_service: ArtifactService,
        workspace_root: Path,
    ) -> None:
        self.task_store = task_store
        self.artifact_service = artifact_service
        self.workspace_root = workspace_root.resolve()

    def create_task(
        self,
        *,
        user_id: str,
        session_id: str,
        goal: str,
        client_request_id: str | None = None,
        budget: TaskBudget | None = None,
    ) -> tuple[TaskRecord, bool]:
        return self.task_store.create_or_dedupe_task(
            user_id=user_id,
            session_id=session_id,
            original_goal=goal,
            active_requirements=[goal],
            steps=build_monthly_report_steps(),
            budget=budget or TaskBudget(max_tool_calls=12, max_replans=2),
            client_request_id=client_request_id,
        )

    def run_task(
        self,
        *,
        task_id: str,
        user_id: str,
        inputs: MonthlyReportInput,
        worker_id: str = "workflow-worker-1",
        run_id: str | None = None,
        force_takeover: bool = False,
        # 确定性故障注入参数（用于 B2、B3、B7 演练）
        stop_after_step: str | None = None,
        crash_after_excel_write_before_receipt: bool = False,
        omit_one_conclusion: bool = False,
        skip_excel_generation: bool = False,
    ) -> MonthlyReportRunResult:
        claimed = self.task_store.claim_task(
            task_id,
            user_id=user_id,
            worker_id=worker_id,
            force_takeover=force_takeover,
        )
        if claimed is None:
            current = self.task_store.get_task(task_id, user_id=user_id)
            return MonthlyReportRunResult(task=current, status=current.status)
        task, lease_token = claimed
        effective_run_id = run_id or f"ask-wf-{task_id[-8:]}-a{len(task.attempts) + 1}"
        self.task_store.start_attempt(
            task_id,
            user_id=user_id,
            run_id=effective_run_id,
            worker_id=worker_id,
            lease_token=lease_token,
            framework_run_id=f"agno-wf-{effective_run_id}",
        )

        # 解析当前有效口径（例如执行中追加的“只算华东区”）
        active_region = inputs.region_filter or _extract_region_requirement(task.active_requirements)
        reused_steps: list[str] = []
        executed_steps: list[str] = []
        counters = {"excel_writes": 0, "external_writes": 0}
        state_bag: dict[str, Any] = {
            "stopped_early": False,
            "needs_verification": False,
            "missing_deliverables": [],
            "excel_artifact_id": None,
            "excel_path": None,
            "conclusions": [],
            "diffs": {},
            "total_diff": 0.0,
            "unmatched_rows": [],
        }

        input_hashes = {
            inputs.period_a_label: _sha256_file(inputs.period_a_path),
            inputs.period_b_label: _sha256_file(inputs.period_b_path),
        }

        def _get_step(step_id: str) -> TaskStep:
            fresh = self.task_store.get_task(task_id, user_id=user_id)
            return next(s for s in fresh.steps if s.step_id == step_id)

        def _check_budget(step_id: str) -> bool:
            fresh = self.task_store.get_task(task_id, user_id=user_id)
            if fresh.budget.used_tool_calls >= fresh.budget.max_tool_calls:
                self.task_store.update_step(
                    task_id,
                    user_id=user_id,
                    step_id=step_id,
                    lease_token=lease_token,
                    status=STEP_STATUS_FAILED,
                    error_message="任务工具调用预算已耗尽",
                )
                state_bag["missing_deliverables"].append(f"步骤 {step_id} 因预算耗尽未完成")
                state_bag["stopped_early"] = True
                return False
            return True

        # ---------------- Step 1: 读取两份月报 ----------------
        def step_read_reports(step_input: Any) -> StepOutput:
            step = _get_step("read_reports")
            if (
                step.status == STEP_STATUS_COMPLETED
                and step.output_data
                and step.output_data.get("input_hashes") == input_hashes
            ):
                reused_steps.append("read_reports")
                return StepOutput(content=step.output_data)

            if not _check_budget("read_reports"):
                return StepOutput(content={"aborted": True}, stop=True)

            self.task_store.update_step(
                task_id, user_id=user_id, step_id="read_reports", lease_token=lease_token, status=STEP_STATUS_RUNNING
            )
            executed_steps.append("read_reports")
            rows_a, sheets_a = _read_monthly_workbook(inputs.period_a_path)
            rows_b, sheets_b = _read_monthly_workbook(inputs.period_b_path)
            payload = {
                "input_hashes": input_hashes,
                "period_a": {"label": inputs.period_a_label, "rows": rows_a, "sheets": sheets_a},
                "period_b": {"label": inputs.period_b_label, "rows": rows_b, "sheets": sheets_b},
            }
            self.task_store.update_step(
                task_id,
                user_id=user_id,
                step_id="read_reports",
                lease_token=lease_token,
                status=STEP_STATUS_COMPLETED,
                output_summary=f"已读取 {inputs.period_a_label}（{len(rows_a)} 行）与 {inputs.period_b_label}（{len(rows_b)} 行）",
                output_data=payload,
                evidence_refs=[f"sha256:{input_hashes[inputs.period_a_label][:12]}", f"sha256:{input_hashes[inputs.period_b_label][:12]}"],
                tool_calls_delta=2,
            )
            if stop_after_step == "read_reports":
                state_bag["stopped_early"] = True
                return StepOutput(content=payload, stop=True)
            return StepOutput(content=payload)

        # ---------------- Step 2: 对齐部门与单位 ----------------
        def step_align_depts(step_input: Any) -> StepOutput:
            if state_bag["stopped_early"]:
                return StepOutput(content={"aborted": True}, stop=True)
            step = _get_step("align_depts")
            prev = step_input.previous_step_content or {}
            if step.status == STEP_STATUS_COMPLETED and step.output_data:
                reused_steps.append("align_depts")
                state_bag["unmatched_rows"] = list(step.output_data.get("unmatched_rows") or [])
                return StepOutput(content=step.output_data)

            if not _check_budget("align_depts"):
                return StepOutput(content={"aborted": True}, stop=True)

            self.task_store.update_step(
                task_id, user_id=user_id, step_id="align_depts", lease_token=lease_token, status=STEP_STATUS_RUNNING
            )
            executed_steps.append("align_depts")
            aligned_a: dict[str, dict[str, Any]] = {}
            aligned_b: dict[str, dict[str, Any]] = {}
            unmatched: list[str] = []

            for r in prev.get("period_a", {}).get("rows", []):
                dept = str(r["department"]).strip()
                region = str(r.get("region") or "").strip()
                amount = _normalize_amount_yuan(float(r["amount"]), str(r.get("unit") or "元"))
                aligned_a[dept] = {"region": region, "amount": aligned_a.get(dept, {}).get("amount", 0.0) + amount}

            for r in prev.get("period_b", {}).get("rows", []):
                dept = str(r["department"]).strip()
                region = str(r.get("region") or "").strip()
                amount = _normalize_amount_yuan(float(r["amount"]), str(r.get("unit") or "元"))
                aligned_b[dept] = {"region": region, "amount": aligned_b.get(dept, {}).get("amount", 0.0) + amount}

            all_depts = sorted(set(aligned_a) | set(aligned_b))
            for dept in all_depts:
                if dept not in aligned_a:
                    unmatched.append(f"{dept}（仅存在于 {inputs.period_b_label}）")
                elif dept not in aligned_b:
                    unmatched.append(f"{dept}（仅存在于 {inputs.period_a_label}）")

            payload = {
                "period_a_label": inputs.period_a_label,
                "period_b_label": inputs.period_b_label,
                "aligned_a": aligned_a,
                "aligned_b": aligned_b,
                "unmatched_rows": unmatched,
            }
            state_bag["unmatched_rows"] = unmatched
            self.task_store.update_step(
                task_id,
                user_id=user_id,
                step_id="align_depts",
                lease_token=lease_token,
                status=STEP_STATUS_COMPLETED,
                output_summary=f"对齐 {len(all_depts)} 个部门，未匹配项 {len(unmatched)} 个",
                output_data=payload,
                tool_calls_delta=1,
            )
            if stop_after_step == "align_depts":
                state_bag["stopped_early"] = True
                return StepOutput(content=payload, stop=True)
            return StepOutput(content=payload)

        # ---------------- Step 3: 计算差额汇总 ----------------
        def step_compute_diff(step_input: Any) -> StepOutput:
            if state_bag["stopped_early"]:
                return StepOutput(content={"aborted": True}, stop=True)
            step = _get_step("compute_diff")
            prev = step_input.previous_step_content or {}
            if (
                step.status == STEP_STATUS_COMPLETED
                and step.output_data
                and step.output_data.get("region_filter") == active_region
            ):
                reused_steps.append("compute_diff")
                state_bag["diffs"] = dict(step.output_data.get("diffs") or {})
                state_bag["total_diff"] = float(step.output_data.get("total_diff") or 0.0)
                return StepOutput(content=step.output_data)

            if not _check_budget("compute_diff"):
                return StepOutput(content={"aborted": True}, stop=True)

            self.task_store.update_step(
                task_id, user_id=user_id, step_id="compute_diff", lease_token=lease_token, status=STEP_STATUS_RUNNING
            )
            executed_steps.append("compute_diff")
            aligned_a = prev.get("aligned_a") or {}
            aligned_b = prev.get("aligned_b") or {}
            rows_summary: list[dict[str, Any]] = []
            diffs: dict[str, float] = {}
            sum_a = 0.0
            sum_b = 0.0

            for dept in sorted(set(aligned_a) | set(aligned_b)):
                region = (aligned_b.get(dept) or aligned_a.get(dept) or {}).get("region", "")
                if active_region and active_region not in region and active_region not in dept:
                    continue
                val_a = round(float(aligned_a.get(dept, {}).get("amount", 0.0)), 2)
                val_b = round(float(aligned_b.get(dept, {}).get("amount", 0.0)), 2)
                diff = round(val_b - val_a, 2)
                sum_a = round(sum_a + val_a, 2)
                sum_b = round(sum_b + val_b, 2)
                diffs[dept] = diff
                rows_summary.append(
                    {
                        "department": dept,
                        "region": region,
                        "period_a": val_a,
                        "period_b": val_b,
                        "diff": diff,
                    }
                )

            total_diff = round(sum_b - sum_a, 2)
            sum_of_diffs = round(sum(diffs.values()), 2)
            assert abs(total_diff - sum_of_diffs) <= 0.01, "差额合计数与分部门差额之和不一致"

            payload = {
                "region_filter": active_region,
                "period_a_label": prev.get("period_a_label", inputs.period_a_label),
                "period_b_label": prev.get("period_b_label", inputs.period_b_label),
                "rows": rows_summary,
                "diffs": diffs,
                "sum_a": sum_a,
                "sum_b": sum_b,
                "total_diff": total_diff,
                "unmatched_rows": prev.get("unmatched_rows") or [],
            }
            state_bag["diffs"] = diffs
            state_bag["total_diff"] = total_diff
            self.task_store.update_step(
                task_id,
                user_id=user_id,
                step_id="compute_diff",
                lease_token=lease_token,
                status=STEP_STATUS_COMPLETED,
                output_summary=f"口径={active_region or '全部大区'}，汇总 {len(rows_summary)} 个部门，总差额 {total_diff:+.2f} 元",
                output_data=payload,
                tool_calls_delta=1,
            )
            if stop_after_step == "compute_diff":
                state_bag["stopped_early"] = True
                return StepOutput(content=payload, stop=True)
            return StepOutput(content=payload)

        # ---------------- Step 4: 生成 Excel 与三条结论（含回执对账防重） ----------------
        def step_emit_deliverable(step_input: Any) -> StepOutput:
            if state_bag["stopped_early"]:
                return StepOutput(content={"aborted": True}, stop=True)
            if not _check_budget("emit_deliverable"):
                return StepOutput(content={"aborted": True}, stop=True)

            prev = step_input.previous_step_content or {}
            self.task_store.update_step(
                task_id, user_id=user_id, step_id="emit_deliverable", lease_token=lease_token, status=STEP_STATUS_RUNNING
            )
            executed_steps.append("emit_deliverable")

            # 按口径与版本派生稳定操作编号，确保重启恢复时可以精确查回原回执
            op_sig = hashlib.sha256(
                json.dumps(
                    {"task_id": task_id, "plan_version": task.plan_version, "rows": prev.get("rows", [])},
                    ensure_ascii=False,
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()[:16]
            excel_op_id = f"write-excel-{op_sig}"
            out_dir = run_outputs_dir(self.workspace_root, f"{task_id}-v{task.plan_version}")
            out_dir.mkdir(parents=True, exist_ok=True)
            excel_path = out_dir / "monthly_diff.xlsx"
            rel_path = excel_path.relative_to(self.workspace_root).as_posix()

            # 1) 写前核实已有回执（B3 核心：文件已写出但回执未提交时先核实内容再复用，绝不盲目重写！）
            fresh_task = self.task_store.get_task(task_id, user_id=user_id)
            existing_receipt = next((r for r in fresh_task.receipts if r.operation_id == excel_op_id), None)

            if not skip_excel_generation:
                reused_existing_file = False
                if existing_receipt is not None and existing_receipt.status == "prepared" and excel_path.is_file():
                    raw_existing = excel_path.read_bytes()
                    check_rep = inspect_artifact_bytes(
                        raw_existing,
                        suffix=".xlsx",
                        filename=excel_path.name,
                        max_bytes=10 * 1024 * 1024,
                        requirements={"required_headers": ["部门", "大区", prev["period_a_label"], prev["period_b_label"], "差额"]},
                    )
                    if check_rep.openable == "passed" and check_rep.content_check == "passed":
                        reused_existing_file = True
                        sha = hashlib.sha256(raw_existing).hexdigest()
                        self.task_store.update_receipt(
                            task_id,
                            user_id=user_id,
                            lease_token=lease_token,
                            operation_id=excel_op_id,
                            status="committed",
                            after_state=rel_path,
                            artifact_sha256=sha,
                        )

                if not reused_existing_file:
                    self.task_store.register_receipt(
                        task_id,
                        user_id=user_id,
                        lease_token=lease_token,
                        step_id="emit_deliverable",
                        operation_id=excel_op_id,
                        operation_type="write",
                        target=rel_path,
                        args_summary={"region_filter": active_region, "row_count": len(prev.get("rows", []))},
                    )
                    excel_bytes = _build_diff_excel_bytes(prev)
                    excel_path.write_bytes(excel_bytes)
                    counters["excel_writes"] += 1
                    if crash_after_excel_write_before_receipt:
                        # B3 演练：文件已落盘，但模拟在提交回执前进程中断！
                        state_bag["stopped_early"] = True
                        state_bag["excel_path"] = excel_path
                        return StepOutput(content={"crashed_before_receipt": True}, stop=True)

                    self.task_store.update_receipt(
                        task_id,
                        user_id=user_id,
                        lease_token=lease_token,
                        operation_id=excel_op_id,
                        status="committed",
                        after_state=rel_path,
                        artifact_sha256=hashlib.sha256(excel_bytes).hexdigest(),
                    )

                art_rec = self.artifact_service.register_file(
                    path=rel_path,
                    summary=f"月报差额汇总表（{active_region or '全部大区'}，总差额 {prev['total_diff']:+.2f} 元）",
                    user_id=user_id,
                    session_id=task.session_id,
                    run_id=effective_run_id,
                    requirements={"required_headers": ["部门", "大区", prev["period_a_label"], prev["period_b_label"], "差额"]},
                )
                state_bag["excel_artifact_id"] = art_rec.artifact_id
                state_bag["excel_path"] = excel_path
            elif inputs.require_excel:
                state_bag["missing_deliverables"].append("缺少必需交付物：月报差额汇总 Excel")

            # 2) 可选外部写操作（例如外部通知）：若回执处于 prepared 且无法核实结果，进入 needs_verification，绝不重放（B3）
            if inputs.external_publish_callback is not None:
                ext_op_id = f"ext-publish-{op_sig}"
                fresh_task = self.task_store.get_task(task_id, user_id=user_id)
                ext_receipt = next((r for r in fresh_task.receipts if r.operation_id == ext_op_id), None)
                if ext_receipt is not None and ext_receipt.status == "prepared":
                    verified = inputs.external_verify_callback(ext_op_id) if inputs.external_verify_callback else None
                    if verified is True:
                        self.task_store.update_receipt(
                            task_id, user_id=user_id, lease_token=lease_token, operation_id=ext_op_id, status="committed"
                        )
                    else:
                        self.task_store.update_receipt(
                            task_id, user_id=user_id, lease_token=lease_token, operation_id=ext_op_id, status="unverified"
                        )
                        self.task_store.update_step(
                            task_id,
                            user_id=user_id,
                            step_id="emit_deliverable",
                            lease_token=lease_token,
                            status=STEP_STATUS_NEEDS_VERIFICATION,
                            error_message="外部写操作回执丢失且无法自动核实，禁止重复写入，请人工确认。",
                        )
                        state_bag["needs_verification"] = True
                        return StepOutput(content={"needs_verification": True}, stop=True)
                elif ext_receipt is None:
                    self.task_store.register_receipt(
                        task_id,
                        user_id=user_id,
                        lease_token=lease_token,
                        step_id="emit_deliverable",
                        operation_id=ext_op_id,
                        operation_type="write",
                        target="external_publish",
                        args_summary={"task_id": task_id},
                    )
                    res_id = inputs.external_publish_callback(ext_op_id)
                    counters["external_writes"] += 1
                    self.task_store.update_receipt(
                        task_id,
                        user_id=user_id,
                        lease_token=lease_token,
                        operation_id=ext_op_id,
                        status="committed",
                        result_id=res_id,
                    )

            # 3) 生成三条可追溯结论并检查是否缺项（B7）
            conclusions = _build_traceable_conclusions(prev)
            if omit_one_conclusion and len(conclusions) > 1:
                conclusions = conclusions[:-1]
            state_bag["conclusions"] = conclusions
            if len(conclusions) < inputs.required_conclusions:
                state_bag["missing_deliverables"].append(
                    f"结论条数不足（实际 {len(conclusions)} 条，要求 {inputs.required_conclusions} 条）"
                )

            if state_bag["missing_deliverables"]:
                self.task_store.update_step(
                    task_id,
                    user_id=user_id,
                    step_id="emit_deliverable",
                    lease_token=lease_token,
                    status=STEP_STATUS_FAILED,
                    error_message="；".join(state_bag["missing_deliverables"]),
                    tool_calls_delta=1,
                )
                return StepOutput(content={"missing": state_bag["missing_deliverables"]}, stop=True)

            self.task_store.update_step(
                task_id,
                user_id=user_id,
                step_id="emit_deliverable",
                lease_token=lease_token,
                status=STEP_STATUS_COMPLETED,
                output_summary=f"已生成可重开 Excel 与 {len(conclusions)} 条来源可追溯结论",
                output_data={"conclusions": conclusions, "artifact_id": state_bag["excel_artifact_id"]},
                artifact_ids=[state_bag["excel_artifact_id"]] if state_bag["excel_artifact_id"] else [],
                tool_calls_delta=1,
            )
            return StepOutput(content={"conclusions": conclusions, "artifact_id": state_bag["excel_artifact_id"]})

        wf = Workflow(
            name="monthly-report-comparison",
            steps=[
                Step(name="read_reports", executor=step_read_reports),
                Step(name="align_depts", executor=step_align_depts),
                Step(name="compute_diff", executor=step_compute_diff),
                Step(name="emit_deliverable", executor=step_emit_deliverable),
            ],
            telemetry=False,
        )
        wf.run(input=task.original_goal)

        if state_bag["needs_verification"]:
            final_task = self.task_store.finish_task(
                task_id,
                user_id=user_id,
                lease_token=lease_token,
                status=TASK_STATUS_NEEDS_VERIFICATION,
                blocker="外部写操作状态未核实，已暂停并禁止重复写入。",
                next_action="请核实外部目标状态后手动确认或关闭。",
            )
        elif state_bag["stopped_early"] and not state_bag["missing_deliverables"]:
            # 模拟中断退出：释放租约但不关闭任务终态，便于重启后由新进程接管续跑
            self.task_store.release_lease(task_id, user_id=user_id, lease_token=lease_token)
            final_task = self.task_store.get_task(task_id, user_id=user_id)
        elif state_bag["missing_deliverables"]:
            final_task = self.task_store.finish_task(
                task_id,
                user_id=user_id,
                lease_token=lease_token,
                status=TASK_STATUS_FAILED,
                blocker="交付验收未通过：" + "；".join(state_bag["missing_deliverables"]),
                next_action="补齐缺失项后重试失败步骤。",
            )
        else:
            final_task = self.task_store.finish_task(
                task_id,
                user_id=user_id,
                lease_token=lease_token,
                status=TASK_STATUS_COMPLETED,
                blocker=None,
                next_action=None,
            )

        return MonthlyReportRunResult(
            task=final_task,
            status=final_task.status,
            excel_artifact_id=state_bag["excel_artifact_id"],
            excel_path=state_bag["excel_path"],
            conclusions=state_bag["conclusions"],
            diffs=state_bag["diffs"],
            total_diff=state_bag["total_diff"],
            unmatched_rows=state_bag["unmatched_rows"],
            missing_deliverables=state_bag["missing_deliverables"],
            reused_steps=reused_steps,
            executed_steps=executed_steps,
            excel_write_count=counters["excel_writes"],
            external_write_count=counters["external_writes"],
        )


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_monthly_workbook(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    wb = load_workbook(str(path), data_only=True)
    try:
        rows: list[dict[str, Any]] = []
        sheet_names = list(wb.sheetnames)
        for sheet in wb.worksheets:
            data = list(sheet.iter_rows(values_only=True))
            if not data:
                continue
            headers = [str(c or "").strip() for c in data[0]]
            for raw in data[1:]:
                if not any(cell is not None and str(cell).strip() != "" for cell in raw):
                    continue
                row_dict = dict(zip(headers, raw))
                dept = row_dict.get("部门") or row_dict.get("department")
                amount = row_dict.get("金额") if "金额" in row_dict else row_dict.get("amount")
                if dept is None or amount is None:
                    continue
                rows.append(
                    {
                        "sheet": sheet.title,
                        "department": str(dept).strip(),
                        "region": str(row_dict.get("大区") or row_dict.get("region") or "").strip(),
                        "amount": float(amount),
                        "unit": str(row_dict.get("单位") or row_dict.get("unit") or "元").strip(),
                    }
                )
        return rows, sheet_names
    finally:
        wb.close()


def _normalize_amount_yuan(value: float, unit: str) -> float:
    u = unit.strip().lower()
    if u in {"万元", "万", "10k"}:
        return round(value * 10000.0, 2)
    return round(value, 2)


def _extract_region_requirement(requirements: list[str]) -> str | None:
    for req in reversed(requirements):
        m = re.search(r"(?:只算|仅统计|只看)\s*(华东|华北|华南|华西|西南|西北|东北)", req)
        if m:
            return m.group(1)
    return None


def _build_diff_excel_bytes(diff_payload: dict[str, Any]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "差额汇总"
    label_a = diff_payload["period_a_label"]
    label_b = diff_payload["period_b_label"]
    ws.append(["部门", "大区", label_a, label_b, "差额"])
    for idx, row in enumerate(diff_payload.get("rows") or [], start=2):
        ws.append([row["department"], row["region"], row["period_a"], row["period_b"], f"=D{idx}-C{idx}"])
    total_row = len(diff_payload.get("rows") or []) + 2
    ws.append(["合计", diff_payload.get("region_filter") or "全部", f"=SUM(C2:C{total_row - 1})", f"=SUM(D2:D{total_row - 1})", f"=SUM(E2:E{total_row - 1})"])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _build_traceable_conclusions(diff_payload: dict[str, Any]) -> list[str]:
    rows = diff_payload.get("rows") or []
    scope_label = diff_payload.get("region_filter") or "全部大区"
    total_diff = float(diff_payload.get("total_diff") or 0.0)
    top_gain = max(rows, key=lambda r: r["diff"]) if rows else None
    unmatched = diff_payload.get("unmatched_rows") or []
    c1 = f"口径「{scope_label}」两期总差额为 {total_diff:+.2f} 元（{diff_payload['period_a_label']} {diff_payload['sum_a']:.2f} → {diff_payload['period_b_label']} {diff_payload['sum_b']:.2f}）。"
    c2 = (
        f"增幅最大的部门是 {top_gain['department']}（{top_gain['region']}），差额 {top_gain['diff']:+.2f} 元。"
        if top_gain
        else "当前口径下无部门数据。"
    )
    c3 = (
        f"未匹配部门共 {len(unmatched)} 项：{'、'.join(unmatched)}，已显式保留核对。"
        if unmatched
        else f"覆盖全部 {len(rows)} 个对齐部门，未发现跨期孤立部门，分部门差额之和与总差额一致。"
    )
    return [c1, c2, c3]
