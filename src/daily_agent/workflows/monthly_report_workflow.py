"""阶段 2.2：基于 Agno Workflow + Step 的两份月报对比顺序任务与恢复编排。

架构边界：
- Agno Workflow + Step 负责固定步骤顺序编排与步骤间结构化输出传递；
- Harness Agent 负责任务要求、输入版本、操作回执（写前登记、重启对账防重）、
  口径修订（如“只算华东区”仅重做受影响步骤）与最终必做项验收。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import time
from pathlib import Path
import re
from typing import Any, Callable

from agno.workflow import Step, StepOutput, Workflow
from daily_agent.workflows.monthly_report_data import (
    _read_monthly_workbook, _extract_region_requirement, _build_diff_excel_bytes,
    _build_traceable_conclusions, _independent_verify_diff_excel, _stable_digest, _sha256_file,
    align, calculate, source_check, reverse_requested, sheet_names,
)
from daily_agent.task_store import StaleWorkerError, TaskConflictError
from daily_agent.artifact_deliverables import run_outputs_dir
from daily_agent.artifact_service import ArtifactService
from daily_agent.artifact_validate import inspect_artifact_bytes
from daily_agent.react_text import local_response_for_simple_input
from daily_agent.s1_execution_policy import (
    DECISION_EXECUTE,
    DECISION_RETRY_READ,
    S1ExecutionPolicy,
)
from daily_agent.s6_verifier_repair import (
    DeliverableSnapshot,
    run_verify_and_repair,
)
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
    output_columns: list[str] | None = None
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
    invalidation_reasons: list[str] = field(default_factory=list)
    verification_passed: bool = False
    excel_write_count: int = 0
    external_write_count: int = 0
    s1_metrics: dict[str, int] = field(default_factory=dict)
    s6_report: dict[str, Any] | None = None
    draft_artifact_ids: list[str] = field(default_factory=list)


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
        # 确定性故障注入参数（用于 B2、B3、B7、R10 演练）
        stop_after_step: str | None = None,
        crash_after_excel_write_before_receipt: bool = False,
        omit_one_conclusion: bool = False,
        skip_excel_generation: bool = False,
        enable_s6_repair: bool = True,
        max_s6_repairs: int = 2,
        inject_missing_column: bool = False,
        inject_wrong_total: bool = False,
        inject_unread_sheets: list[str] | None = None,
        inject_unreadable_excel: bool = False,
        inject_missing_conclusion_first_draft: bool = False,
        inject_persistent_defect: bool = False,
        permission_checker: Callable[[str], tuple[bool, str | None]] | None = None,
        read_workbook_fn: Callable[[Path], tuple[list[dict[str, Any]], list[str]]] | None = None,
        s1_max_transient_retries: int = 1,
        cancellation_check: Callable[[], bool] | None = None,
        progress: Callable[[str], None] | None = None,
        register_versions: Callable[[MonthlyReportRunResult], None] | None = None,
    ) -> MonthlyReportRunResult:
        current = self.task_store.get_task(task_id, user_id=user_id)
        if [s.step_id for s in current.steps] != [s.step_id for s in build_monthly_report_steps()]:
            raise TaskConflictError("任务不是受支持的月报计划。")
        if inputs.period_a_label == inputs.period_b_label or any(
            name in {"部门", "大区", "差额", "变化率", "增幅"} or name.startswith("=")
            for name in (inputs.period_a_label, inputs.period_b_label)
        ):
            inputs = replace(inputs, period_a_label="A期", period_b_label="B期")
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
            framework_run_id=None,
        )

        # 解析当前有效口径（例如执行中追加的“只算华东区”）
        store = self.task_store
        lease = dict(task_id=task_id, user_id=user_id, lease_token=lease_token)
        result = MonthlyReportRunResult(task=task, status="running")
        policy = S1ExecutionPolicy(max_tool_calls=task.budget.max_tool_calls,
                                   max_transient_retries=s1_max_transient_retries)
        paths = {"a": inputs.period_a_path, "b": inputs.period_b_path}
        labels = [inputs.period_a_label, inputs.period_b_label]
        columns = inputs.output_columns or ["部门", "大区", *labels, "差额"]
        started = time.monotonic()
        state = {}
        raw = {}
        current_step = "read_reports"
        paused = False

        def fresh():
            return store.get_task(task_id, user_id=user_id)

        def guard(action, *, charge=False):
            nonlocal paused
            if cancellation_check and cancellation_check():
                store.cancel_task(task_id, user_id=user_id, reason="用户取消任务")
            if not store.verify_active_lease(**lease):
                raise StaleWorkerError("执行权已失效。")
            if permission_checker:
                ok, reason = permission_checker(action)
                if not ok:
                    raise PermissionError(reason or "授权已失效。")
            rec = fresh()
            if rec.pause_requested:
                paused = True
                raise TaskConflictError("已按要求暂停")
            if time.monotonic() - started >= rec.budget.max_duration_seconds:
                raise ValueError("任务耗时预算耗尽")
            if charge:
                if rec.budget.used_tool_calls >= rec.budget.max_tool_calls:
                    raise ValueError("任务工具调用预算耗尽")
                store.update_step(**lease, step_id=current_step, status=STEP_STATUS_RUNNING, tool_calls_delta=1)
            return rec

        def begin(step_id, versions):
            nonlocal current_step
            current_step = step_id
            rec = guard(step_id)
            if progress:
                progress(step_id)
            step = next(s for s in rec.steps if s.step_id == step_id)
            if step.status == STEP_STATUS_COMPLETED:
                if step.input_versions == versions and step.output_data and step_id != "emit_deliverable":
                    result.reused_steps.append(step_id)
                    return step.output_data
                why = "缺少旧输入版本" if not step.input_versions else "输入、依赖或口径改变"
                reason = f"{step_id} {why}，重新核验"
                result.invalidation_reasons.append(reason)
                store.invalidate_steps(**lease, step_ids=[step_id], reason=reason)
            store.update_step(**lease, step_id=step_id, status=STEP_STATUS_RUNNING)
            result.executed_steps.append(step_id)
            return None

        def done(data, versions, summary, **kw):
            nonlocal paused
            store.update_step(**lease, step_id=current_step, status=STEP_STATUS_COMPLETED,
                              output_summary=summary, output_data=data, input_versions=versions, **kw)
            paused = stop_after_step == current_step
            return StepOutput(content=data, stop=paused)

        def read_one(slot, reader, only=None):
            args = {"slot":slot, "filename":paths[slot].name, "sheets":sorted(only or [])}
            while True:
                guard("read_workbook", charge=True)
                call = dict(tool_name="read_workbook", arguments=args, operation_type="read",
                            input_version=state["hashes"][slot])
                decision = policy.decide(**call)
                if decision.action not in {DECISION_EXECUTE, DECISION_RETRY_READ}:
                    raise ValueError(decision.reason)
                try:
                    rows, sheets = reader(paths[slot], only=only) if only is not None else reader(paths[slot])
                except TimeoutError:
                    policy.record_outcome(**call, status="timeout", result_summary="读取超时")
                    continue
                policy.record_outcome(**call, status="success", result_summary=f"{len(rows)} 行")
                return {"rows":rows, "sheets":sheets}

        def read_reports(step_input):
            guard("read_workbook")
            hashes = state["hashes"] = {k:_sha256_file(v) for k,v in paths.items()}
            versions = {"a":hashes["a"], "b":hashes["b"], "labels":_stable_digest(dict(enumerate(labels))),
                        "schema":"region-department-v2"}
            cached = begin("read_reports", versions)
            if cached:
                raw.update(cached)
                return StepOutput(content=raw)
            for k in paths:
                selected = None
                if inject_unread_sheets:
                    selected = set(sheet_names(paths[k])) - set(inject_unread_sheets)
                source = read_one(k, read_workbook_fn or _read_monthly_workbook, selected)
                raw[k] = source
            return done(raw, versions, "读取两期工作簿", evidence_refs=list(hashes.values()))

        def align_depts(step_input):
            versions = {"inputs":_stable_digest(raw)}
            cached = begin("align_depts", versions)
            if cached:
                return StepOutput(content=cached)
            guard("align_depts", charge=True)
            return done(align(raw), versions, "按大区、部门对齐并统一金额单位")

        def set_result(data):
            result.total_diff = data["total_diff"]
            result.diffs = data["diffs"]
            result.unmatched_rows = data["unmatched_rows"]
            state["data"] = data

        def compute_diff(step_input):
            groups = step_input.previous_step_content
            rec = fresh()
            region = inputs.region_filter or _extract_region_requirement(rec.active_requirements)
            reverse = reverse_requested(rec.active_requirements)
            state.update(region=region, reverse=reverse, version=rec.plan_version)
            versions = {"alignment":_stable_digest(groups), "scope":region or "ALL", "reverse":str(reverse)}
            cached = begin("compute_diff", versions)
            if cached:
                set_result(cached)
                return StepOutput(content=cached)
            guard("compute_diff", charge=True)
            data = calculate(groups, inputs, region, reverse)
            set_result(data)
            return done(data, versions, f"{region or '全部地区'}，差额 {result.total_diff:+.2f} 元")

        def before_write(action):
            nonlocal paused
            rec = guard(action)
            if rec.plan_version != state["version"]:
                paused = True
                raise TaskConflictError("执行中口径发生变化，请按最新要求继续。")
            if any(_sha256_file(path) != state["hashes"][k] for k,path in paths.items()):
                paused = True
                raise TaskConflictError("输入文件已更新，需重新读取。")

        def publish(signature):
            if not inputs.external_publish_callback:
                return
            before_write("external_publish")
            op = "ext-publish-" + signature
            old = next((r for r in fresh().receipts if r.operation_id == op), None)
            if old:
                if old.status == "committed":
                    return
                if not inputs.external_verify_callback or inputs.external_verify_callback(op) is not True:
                    result.status = TASK_STATUS_NEEDS_VERIFICATION
                    raise ValueError("外部操作结果无法核实，禁止重放。")
                store.update_receipt(**lease, operation_id=op, status="committed")
                return
            guard("external_publish", charge=True)
            store.register_receipt(**lease, operation_id=op, operation_type="write",
                                   step_id=current_step, target="external_publish",args_summary={"task_id":task_id})
            try:
                before_write("external_publish")
                result.external_write_count += 1
                rid = inputs.external_publish_callback(op)
                store.update_receipt(**lease, operation_id=op, status="committed", result_id=rid)
            except Exception:
                result.status = TASK_STATUS_NEEDS_VERIFICATION
                raise ValueError("外部操作回执未知，请核实后继续。")

        def emit_deliverable(step_input):
            nonlocal paused
            data = state["data"]
            versions = {"compute":_stable_digest(data), "columns":str(columns)}
            begin("emit_deliverable", versions)
            before_write("write_excel")
            payload = dict(task_id=task_id, plan_version=state["version"], rows=data["rows"])
            if inputs.output_columns:
                payload["output_columns"] = columns
            signature = _stable_digest(payload)[:16]
            operation = "write-excel-" + signature
            directory = run_outputs_dir(self.workspace_root, f"{task_id}-v{state['version']}")
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"monthly_diff_{signature[:8]}.xlsx"
            relative = path.relative_to(self.workspace_root).as_posix()
            result.conclusions = _build_traceable_conclusions(data)
            if omit_one_conclusion or inject_missing_conclusion_first_draft:
                result.conclusions = result.conclusions[:-1]
            if skip_excel_generation:
                if inputs.require_excel:
                    result.missing_deliverables.append("缺少必需交付物 Excel")
                if len(result.conclusions) < inputs.required_conclusions:
                    result.missing_deliverables.append("结论条数不足")
                if result.missing_deliverables:
                    raise ValueError("，".join(result.missing_deliverables))
                result.verification_passed = True
                return done({"conclusions":result.conclusions}, versions, "结论已生成")

            def write(content):
                before_write("write_excel")
                guard("write_excel", charge=True)
                path.write_bytes(content)
                result.excel_write_count += 1

            old = next((r for r in fresh().receipts if r.operation_id == operation), None)
            if not old or not path.is_file():
                store.register_receipt(**lease, operation_id=operation, operation_type="write",
                                       target=relative, step_id=current_step, args_summary={"columns":columns})
                cols = [c for c in columns if c != "差额"] if inject_missing_column else columns
                write(b"invalid" if inject_unreadable_excel else _build_diff_excel_bytes(data, columns=cols))
                if crash_after_excel_write_before_receipt:
                    result.excel_path = path
                    paused = True
                    return StepOutput(content={"prepared":True}, stop=True)

            def coverage():
                expected = {f"{k}:{s}" for k,path in paths.items() for s in sheet_names(path)}
                actual = {f"{k}:{s}" for k in paths for s in raw[k]["sheets"]}
                return sorted(actual), sorted(expected-actual)

            def snapshot(version, *, wrong_total=False):
                read, missing = coverage()
                _, expected = source_check(raw, state["region"], state["reverse"])
                return DeliverableSnapshot(
                    version=version, excel_bytes=path.read_bytes(), filename=path.name,
                    total_sheets=len(read)+len(missing), read_sheets=read, unread_sheets=missing,
                    computed_total=result.total_diff+(99 if wrong_total else 0), expected_total=expected,
                    required_headers=columns, conclusions=result.conclusions,
                    required_conclusions=inputs.required_conclusions,
                )

            def repair(snap, steps):
                before_write("write_excel")
                store.charge_repair(**lease)
                draft = path.with_name(f"{path.stem}_draft_{snap.version}.xlsx")
                draft.write_bytes(snap.excel_bytes)
                result.draft_artifact_ids.append("draft-file:" + draft.relative_to(self.workspace_root).as_posix())
                if inject_persistent_defect:
                    return replace(snap, version=snap.version+1)
                if "read_missing_sheets" in steps:
                    for k in {s.split(":",1)[0] for s in snap.unread_sheets}:
                        missing = {s.split(":",1)[1] for s in snap.unread_sheets if s.startswith(k+":")}
                        extra = read_one(k, _read_monthly_workbook, missing)
                        raw[k]["rows"].extend(extra["rows"])
                        raw[k]["sheets"].extend(extra["sheets"])
                    store.update_step(**lease, step_id="read_reports", status=STEP_STATUS_COMPLETED, output_data=raw)
                    groups = align(raw)
                    store.update_step(**lease, step_id="align_depts", status=STEP_STATUS_COMPLETED,
                                      output_data=groups, input_versions={"inputs":_stable_digest(raw)})
                    set_result(calculate(groups, inputs, state["region"], state["reverse"]))
                    store.update_step(**lease, step_id="compute_diff", status=STEP_STATUS_COMPLETED,
                                      output_data=state["data"], output_summary=f"补读后差额 {result.total_diff:+.2f} 元")
                if "recompute_total" in steps:
                    set_result(calculate(align(raw), inputs, state["region"], state["reverse"]))
                result.conclusions = _build_traceable_conclusions(state["data"])
                if "rebuild_excel" in steps or "recompute_total" in steps:
                    write(_build_diff_excel_bytes(state["data"], columns=columns))
                return snapshot(snap.version+1)

            budget = fresh().budget
            report = run_verify_and_repair(
                initial_snapshot=snapshot(1, wrong_total=inject_wrong_total), repair_fn=repair,
                max_repairs=min(2, max_s6_repairs, max(0,budget.max_replans-budget.used_replans)),
                enable_repair=enable_s6_repair and not omit_one_conclusion,
            )
            result.s6_report = dict(final_status=report.final_status, passed=report.passed,
                                    repair_attempts=report.repair_attempts, stopped_reason=report.stopped_reason,
                                    executed_repair_steps=report.executed_repair_steps, versions=report.versions,
                                    final_verification=report.final_verification.to_dict())
            if not report.passed:
                raise ValueError(report.stopped_reason)
            source_rows, source_total = source_check(raw, state["region"], state["reverse"])
            ok, error = _independent_verify_diff_excel(path.read_bytes(), expected_rows=source_rows,
                expected_total_diff=source_total, required_headers=columns, labels=labels, reverse=state["reverse"])
            if not ok:
                result.s6_report.update(passed=False, final_status="incomplete", stopped_reason=error)
                raise ValueError(error)
            before_write("register_file")
            store.update_receipt(**lease, operation_id=operation, status="committed",
                                 after_state=relative, artifact_sha256=_sha256_file(path))
            art = self.artifact_service.register_file(path=relative, user_id=user_id, session_id=task.session_id, project_id=task.project_id,
                run_id=effective_run_id, summary=f"月报差额 {source_total:+.2f} 元",requirements={"required_headers":columns})
            result.excel_artifact_id = art.artifact_id
            result.excel_path = path
            result.verification_passed = True
            publish(signature)
            return done(dict(conclusions=result.conclusions,artifact_id=art.artifact_id,
                             verification_report=result.s6_report,draft_artifact_ids=result.draft_artifact_ids),
                        versions, "实际文件与源行已复核",artifact_ids=[art.artifact_id])

        def protected(fn):
            def execute(step_input):
                try:
                    return fn(step_input)
                except (StaleWorkerError, TaskConflictError) as exc:
                    if not paused:
                        result.missing_deliverables.append(str(exc))
                except Exception as exc:
                    if not result.missing_deliverables:
                        result.missing_deliverables.append(str(exc))
                return StepOutput(content={"stopped":True}, stop=True)
            return Step(name=fn.__name__, executor=execute, max_retries=0)

        workflow = Workflow(name="monthly-report-comparison", telemetry=False,
                            steps=[protected(fn) for fn in (read_reports,align_depts,compute_diff,emit_deliverable)])
        try:
            response = workflow.run(input=task.original_goal)
            store.record_framework_run(**lease, framework_run_id=getattr(response, "run_id", None))
            if paused:
                store.release_lease(**lease, pause_task=True)
            elif result.missing_deliverables or not result.verification_passed:
                raise ValueError("未通过交付验收")
            else:
                before_write("complete")
                if register_versions:
                    register_versions(result)
                    before_write("complete")
                store.finish_task(**lease, status=TASK_STATUS_COMPLETED, expected_plan_version=state["version"])
        except StaleWorkerError:
            pass
        except Exception as exc:
            if store.verify_active_lease(**lease):
                if paused:
                    store.release_lease(**lease, pause_task=True)
                else:
                    if not result.missing_deliverables:
                        result.missing_deliverables.append(str(exc))
                    error = "，".join(result.missing_deliverables)
                    unknown = result.status == TASK_STATUS_NEEDS_VERIFICATION
                    store.update_step(**lease, step_id=current_step, error_message=error,
                                      status=STEP_STATUS_NEEDS_VERIFICATION if unknown else STEP_STATUS_FAILED)
                    store.finish_task(**lease, status=TASK_STATUS_NEEDS_VERIFICATION if unknown else TASK_STATUS_FAILED,
                                      blocker=error, next_action="核实回执" if unknown else "核实输入后重试")
        result.task = fresh()
        result.status = result.task.status
        result.s1_metrics = dict(policy.metrics)
        return result
