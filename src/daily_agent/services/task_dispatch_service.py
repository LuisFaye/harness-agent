"""R09/R10/R11 共享业务任务分发与执行服务。

将普通对话（POST /ask、POST /ask/stream）、显式任务执行（POST /tasks/{id}/execute）
以及通用自动化（AutomationExecutor）统一接到真实的月报 Agno Workflow + TaskStore +
ArtifactService + S1/S6 闭环上，同时保持简单问候、显式技能与普通问答原行为不变。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Any, Callable
import uuid

from daily_agent.artifact_service import ArtifactService
from daily_agent.attachment_service import AttachmentRecord, AttachmentService
from daily_agent.automation_executor import ExecutionOutcome
from daily_agent.automation_models import AutomationDelivery, AutomationPlan
from daily_agent.services.agent_profiles import AgentProfileStore
from daily_agent.services.runtime_capabilities import CollaborationFeatureFlags
from daily_agent.services.task_routing import (
    RouteDecision,
    classify_chat_request,
    is_supported_monthly_report_query,
)
from daily_agent.services.team_runner import (
    TeamCollaborationRunner,
    TeamExecutionResult,
    build_collaboration_plan,
)
from daily_agent.task_models import (
    TASK_STATUS_COMPLETED,
    TASK_STATUS_WAITING_INPUT,
    TaskBudget,
    TaskRecord,
)
from daily_agent.task_store import TaskConflictError, TaskStore
from daily_agent.workflows.monthly_report_workflow import (
    MonthlyReportInput,
    MonthlyReportRunResult,
    MonthlyReportWorkflowRunner,
    build_monthly_report_steps,
    should_plan_complex_task,
)


@dataclass
class TaskDispatchOutcome:
    handled: bool
    status: str = "success"  # success | needs_input | error | cancelled | needs_verification | needs_confirmation
    response_text: str = ""
    task: TaskRecord | None = None
    workflow_result: MonthlyReportRunResult | None = None
    team_result: TeamExecutionResult | None = None
    route_decision: RouteDecision | None = None
    execution_source: str = "monthly_report_workflow"
    deduped: bool = False
    artifact_ids: list[str] | None = None
    missing_info: list[str] | None = None
    stop_reason: str = ""
    queued_followups: list[dict[str, Any]] | None = None


class TaskWorkflowDispatcher:
    """共享的受控任务提交、统一路由、月报 Workflow 与 Agno Team 协作调度服务（R09/R10/R11 + Phase B/C/D）。"""

    def __init__(
        self,
        *,
        task_store: TaskStore,
        attachment_service: AttachmentService,
        artifact_service: ArtifactService,
        workspace_root_resolver: Callable[[str], Path],
        project_access_checker: Callable[[str, str], bool] | None = None,
        deliverable_version_store: Any | None = None,
        followup_handler: Callable | None = None,
        team_runner: TeamCollaborationRunner | None = None,
        profile_store: AgentProfileStore | None = None,
        collaboration_flags: CollaborationFeatureFlags | None = None,
    ) -> None:
        self.task_store = task_store
        self.attachment_service = attachment_service
        self.artifact_service = artifact_service
        self.workspace_root_resolver = workspace_root_resolver
        self.project_access_checker = project_access_checker
        self.deliverable_version_store = deliverable_version_store
        self.followup_handler = followup_handler
        self.profile_store = profile_store or AgentProfileStore()
        self.collaboration_flags = collaboration_flags
        self.team_runner = team_runner

    def try_handle_chat_request(
        self,
        *,
        query: str,
        user_id: str,
        session_id: str,
        run_id: str,
        attachment_ids: list[str],
        client_request_id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        execution_preference: str = "auto",
        profile_id: str | None = None,
        code_directory: Path | None = None,
        prepare_only: bool = False,
        emit_trace: Callable[[dict[str, Any]], None] | None = None,
        emit_status: Callable[[dict[str, Any]], None] | None = None,
        emit_delta: Callable[[str], None] | None = None,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> TaskDispatchOutcome:
        """统一受理 /ask 与 /ask/stream：已有任务按已存执行器继续，新请求经 task_routing 分流。"""
        text = str(query or "").strip()
        if not text or text.startswith("/"):
            return TaskDispatchOutcome(handled=False)

        # 显式指定了已有 task_id -> 直接续跑该任务（按服务端已存 execution_kind）
        if task_id:
            if prepare_only:
                return TaskDispatchOutcome(handled=False)
            return self.execute_existing_task(
                task_id=task_id,
                user_id=user_id,
                session_id=session_id,
                run_id=run_id,
                attachment_ids=attachment_ids or None,
                profile_id=profile_id,
                emit_trace=emit_trace,
                emit_status=emit_status,
                emit_delta=emit_delta,
                cancellation_check=cancellation_check,
            )

        # 校验项目归属（若指定）
        if project_id and self.project_access_checker is not None:
            if not self.project_access_checker(user_id, project_id):
                raise PermissionError("当前用户无权访问指定项目。")

        resolved_attachments = self._resolve_authorized_attachments(
            user_id=user_id,
            session_id=session_id,
            attachment_ids=attachment_ids,
        )
        decision = classify_chat_request(
            query=text,
            attachments=resolved_attachments,
            execution_preference=execution_preference,
            profile_id=profile_id,
            flags=self.collaboration_flags,
            code_directory=code_directory,
            has_existing_task=False,
        )

        if decision.route == "single":
            return TaskDispatchOutcome(handled=False, route_decision=decision, execution_source="agent_loop")

        if decision.route == "needs_input":
            return TaskDispatchOutcome(
                handled=True,
                status="needs_input",
                response_text=decision.reason,
                route_decision=decision,
                execution_source="team_routing",
                missing_info=list(decision.missing_info),
                stop_reason=decision.reason,
            )

        if decision.route == "error":
            return TaskDispatchOutcome(
                handled=True,
                status="error",
                response_text=decision.reason,
                route_decision=decision,
                execution_source="team_routing",
                stop_reason=decision.reason,
            )

        if decision.route == "team":
            if self.team_runner is None:
                if execution_preference == "team":
                    return TaskDispatchOutcome(
                        handled=True,
                        status="error",
                        response_text="当前服务未启用多智能体协作执行器，请切换到单智能体模式或联系管理员。",
                        route_decision=decision,
                        execution_source="team_routing",
                        stop_reason="Team 执行器未就绪",
                    )
                return TaskDispatchOutcome(handled=False, route_decision=decision, execution_source="agent_loop")

            return self._handle_new_team_request(
                query=text,
                user_id=user_id,
                session_id=session_id,
                run_id=run_id,
                attachments=resolved_attachments,
                decision=decision,
                execution_preference=execution_preference,
                profile_id=profile_id,
                code_directory=code_directory,
                client_request_id=client_request_id,
                project_id=project_id,
                prepare_only=prepare_only,
                emit_trace=emit_trace,
                emit_status=emit_status,
                emit_delta=emit_delta,
                cancellation_check=cancellation_check,
            )

        # 固定业务流程：两期月报 Workflow
        excel_records = self._resolve_authorized_excel_attachments(
            user_id=user_id,
            session_id=session_id,
            attachment_ids=attachment_ids,
        )
        if len(excel_records) != 2 or len(attachment_ids) != 2:
            return TaskDispatchOutcome(
                handled=True,
                status="needs_input",
                response_text=(
                    f"执行两期月报对比需要恰好 2 份已上传的 Excel 工作簿（当前仅检测到 {len(excel_records)} 份）。"
                    "请先在当前会话上传两期 `.xlsx` 月报后再重新发起。"
                ),
                route_decision=decision,
                missing_info=["请上传恰好 2 份 Excel (.xlsx) 月报文件"],
                stop_reason="缺少必需的月报输入附件",
            )

        input_versions = {
            f"attachment_{idx}": f"{rec.id}:{_sha256_file(Path(rec.storage_path))[:16]}"
            for idx, rec in enumerate(excel_records[:2])
        }
        task, created = self.task_store.create_or_dedupe_task(
            user_id=user_id,
            session_id=session_id,
            project_id=project_id,
            original_goal=text,
            active_requirements=[text],
            steps=build_monthly_report_steps(),
            budget=TaskBudget(max_tool_calls=12, max_replans=2),
            client_request_id=client_request_id,
            extra_fingerprint={"attachment_versions": input_versions},
            attachment_ids=[rec.id for rec in excel_records],
        )
        # 幂等去重命中且任务已终态/运行中 -> 直接返回已存在任务，绝不重复运行
        if not created and task.status == TASK_STATUS_COMPLETED:
            return self._outcome_from_existing_completed_task(task, deduped=True)

        if not created or prepare_only:
            return TaskDispatchOutcome(handled=True, status=task.status, task=task, deduped=not created,
                                       route_decision=decision,
                                       response_text=f"已受理任务 {task.task_id}，当前状态 {task.status}。")
        return self._run_monthly_workflow(
            task_id=task.task_id,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
            excel_records=excel_records[:2],
            emit_status=emit_status,
            emit_delta=emit_delta,
            cancellation_check=cancellation_check,
        )

    def _handle_new_team_request(
        self,
        *,
        query: str,
        user_id: str,
        session_id: str,
        run_id: str,
        attachments: list[AttachmentRecord],
        decision: RouteDecision,
        execution_preference: str,
        profile_id: str | None,
        code_directory: Path | None,
        client_request_id: str | None,
        project_id: str | None,
        prepare_only: bool,
        emit_trace: Callable[[dict[str, Any]], None] | None,
        emit_status: Callable[[dict[str, Any]], None] | None,
        emit_delta: Callable[[str], None] | None,
        cancellation_check: Callable[[], bool] | None,
    ) -> TaskDispatchOutcome:
        _, planned_steps, profile_revisions = build_collaboration_plan(
            scenario=decision.scenario,
            attachments=attachments,
            profile_store=self.profile_store,
            profile_override_id=profile_id,
            code_directory=code_directory,
        )
        input_versions = {
            f"attachment_{idx}": f"{rec.id}:{_sha256_file(Path(rec.storage_path))[:16]}"
            for idx, rec in enumerate(attachments)
        }
        task, created = self.task_store.create_or_dedupe_task(
            user_id=user_id,
            session_id=session_id,
            project_id=project_id,
            original_goal=query,
            active_requirements=[query],
            steps=planned_steps,
            budget=TaskBudget(max_tool_calls=18, max_replans=2),
            client_request_id=client_request_id,
            extra_fingerprint={
                "execution_preference": execution_preference,
                "execution_kind": decision.execution_kind,
                "profile_id": profile_id or "",
                "attachment_versions": input_versions,
            },
            attachment_ids=[rec.id for rec in attachments],
        )
        if created:
            from daily_agent.services.task_actions import TaskMemberRepository

            task = TaskMemberRepository(self.task_store).update_task_execution_meta(
                task.task_id,
                user_id=user_id,
                execution_kind=decision.execution_kind,
                team_mode=decision.team_mode,
                route_reason=decision.reason,
                profile_revisions=profile_revisions,
                message_run_id=run_id,
            )

        if not created and task.status == TASK_STATUS_COMPLETED:
            return TaskDispatchOutcome(
                handled=True,
                status="success",
                response_text=self._format_completed_team_response(task),
                task=task,
                route_decision=decision,
                execution_source=decision.execution_kind,
                deduped=True,
                stop_reason="幂等命中已完成协作任务",
            )

        if not created or prepare_only:
            return TaskDispatchOutcome(
                handled=True,
                status=task.status,
                task=task,
                route_decision=decision,
                execution_source=decision.execution_kind,
                deduped=not created,
                response_text=f"已受理协作任务 {task.task_id}，当前状态 {task.status}。",
            )

        return self._run_team_task(
            task=task,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
            attachments=attachments,
            decision=decision,
            profile_id=profile_id,
            code_directory=code_directory,
            emit_trace=emit_trace,
            emit_status=emit_status,
            emit_delta=emit_delta,
            cancellation_check=cancellation_check,
        )

    def _run_team_task(
        self,
        *,
        task: TaskRecord,
        user_id: str,
        session_id: str,
        run_id: str,
        attachments: list[AttachmentRecord],
        decision: RouteDecision,
        profile_id: str | None = None,
        code_directory: Path | None = None,
        emit_trace: Callable[[dict[str, Any]], None] | None = None,
        emit_status: Callable[[dict[str, Any]], None] | None = None,
        emit_delta: Callable[[str], None] | None = None,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> TaskDispatchOutcome:
        assert self.team_runner is not None
        team_res = self.team_runner.run_task(
            task=task,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
            attachments=attachments,
            team_mode=decision.team_mode or task.team_mode or "coordinate",
            scenario=decision.scenario,
            route_reason=decision.reason or (task.route_reason or ""),
            use_parallel=decision.use_parallel,
            profile_override_id=profile_id,
            code_directory=code_directory,
            emit_trace=emit_trace,
            emit_status=emit_status,
            emit_delta=emit_delta,
            cancellation_check=cancellation_check,
        )

        # 处理独立排队问题（kind="queue"）
        final_task = team_res.task
        queued_followups: list[dict[str, Any]] = []
        response_text = team_res.response_text
        if final_task is not None:
            queued_followups = [
                {"instruction_id": inst.instruction_id, "content": inst.content, "status": inst.status}
                for inst in final_task.instructions
                if inst.kind == "queue" and inst.status == "pending"
            ]
            if team_res.status == "success" and queued_followups and self.followup_handler:
                extra_lines: list[str] = []
                for item in queued_followups:
                    key = (final_task.task_id, user_id, item["instruction_id"])
                    if not self.task_store.advance_followup(*key, "pending", "running"):
                        continue
                    try:
                        item["answer"] = self.followup_handler(final_task, item)
                        item["status"] = "applied"
                        extra_lines.extend(["", "### 独立追问", item["content"], str(item["answer"])])
                    except Exception:
                        item["status"] = "failed"
                        extra_lines.append("\n排队问题未能回答，请单独重试。")
                    self.task_store.advance_followup(*key, "running", item["status"], item.get("answer"))
                final_task = self.task_store.get_task(final_task.task_id, user_id=user_id)
                team_res.task = final_task
                if extra_lines:
                    response_text = response_text + "\n" + "\n".join(extra_lines)

        return TaskDispatchOutcome(
            handled=True,
            status=team_res.status,
            response_text=response_text,
            task=final_task,
            team_result=team_res,
            route_decision=decision,
            execution_source=final_task.execution_kind if final_task else decision.execution_kind,
            missing_info=list(team_res.missing_info),
            stop_reason=team_res.stop_reason,
            queued_followups=queued_followups,
        )

    def execute_existing_task(
        self,
        *,
        task_id: str,
        user_id: str,
        session_id: str | None = None,
        run_id: str | None = None,
        attachment_ids: list[str] | None = None,
        profile_id: str | None = None,
        stop_after_step: str | None = None,
        inject_missing_column: bool = False,
        inject_wrong_total: bool = False,
        inject_unread_sheets: list[str] | None = None,
        inject_unreadable_excel: bool = False,
        inject_missing_conclusion_first_draft: bool = False,
        inject_persistent_defect: bool = False,
        crash_after_excel_write_before_receipt: bool = False,
        output_columns: list[str] | None = None,
        emit_trace: Callable[[dict[str, Any]], None] | None = None,
        emit_status: Callable[[dict[str, Any]], None] | None = None,
        emit_delta: Callable[[str], None] | None = None,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> TaskDispatchOutcome:
        """执行或恢复已有任务（自动按服务端保存的 execution_kind 路由至月报 Workflow 或 Agno Team）。"""
        task = self.task_store.get_task(task_id, user_id=user_id)
        if session_id and session_id != task.session_id:
            raise PermissionError("会话与任务不匹配。")
        if task.project_id and (not self.project_access_checker or not self.project_access_checker(user_id, task.project_id)):
            raise PermissionError("项目访问权限已失效。")
        eff_session = task.session_id

        # 协作任务恢复路径（不走月报校验）
        if str(task.execution_kind or "").startswith("team_"):
            if task.status in {"cancelled", "completed"}:
                return TaskDispatchOutcome(
                    handled=True,
                    status="cancelled" if task.status == "cancelled" else "success",
                    response_text=(
                        "该协作任务已取消（不可逆终态），未重新执行。"
                        if task.status == "cancelled"
                        else self._format_completed_team_response(task)
                    ),
                    task=task,
                    execution_source=task.execution_kind,
                    deduped=True,
                    stop_reason=task.blocker or ("任务已完成" if task.status == "completed" else "任务已取消"),
                )
            if self.team_runner is None:
                raise TaskConflictError("当前服务未注册多智能体协作执行器。")
            resolved_ids = attachment_ids or list(task.attachment_ids)
            attachments = self._resolve_authorized_attachments(
                user_id=user_id,
                session_id=eff_session,
                attachment_ids=resolved_ids,
            )
            if attachment_ids and attachment_ids != task.attachment_ids:
                self._bind_task_attachments(task.task_id, user_id=user_id, attachment_ids=[r.id for r in attachments])
                task = self.task_store.get_task(task.task_id, user_id=user_id)
            decision = classify_chat_request(
                query=task.original_goal,
                attachments=attachments,
                execution_preference="team",
                flags=self.collaboration_flags,
            )
            resolved_profile_id = profile_id or next(
                (pid for pid in (task.profile_revisions or {}) if pid != "coordinator"),
                None,
            )
            return self._run_team_task(
                task=task,
                user_id=user_id,
                session_id=eff_session,
                run_id=run_id or f"ask-team-{uuid.uuid4().hex[:10]}",
                attachments=attachments,
                decision=RouteDecision(
                    route="team",
                    execution_kind=task.execution_kind,
                    team_mode=task.team_mode or decision.team_mode or "coordinate",
                    scenario=decision.scenario,
                    reason=task.route_reason or decision.reason,
                    use_parallel=task.execution_kind == "team_parallel",
                ),
                profile_id=resolved_profile_id,
                emit_trace=emit_trace,
                emit_status=emit_status,
                emit_delta=emit_delta,
                cancellation_check=cancellation_check,
            )

        if not is_supported_monthly_report_query(task.original_goal):
            raise TaskConflictError("该目标没有可用的月报执行器。")
        if task.status in {"cancelled", "completed"}:
            return TaskDispatchOutcome(
                handled=True,
                status="cancelled" if task.status == "cancelled" else "success",
                response_text=(
                    "该任务已取消（不可逆终态），未重新执行。"
                    if task.status == "cancelled"
                    else self._format_completed_response(task)
                ),
                task=task,
                deduped=True,
                stop_reason=task.blocker or ("任务已完成" if task.status == "completed" else "任务已取消"),
            )

        resolved_ids = attachment_ids or self._read_bound_attachments(task)
        excel_records = self._resolve_authorized_excel_attachments(
            user_id=user_id,
            session_id=eff_session,
            attachment_ids=resolved_ids,
        )
        if len(excel_records) != 2 or len(resolved_ids) != 2:
            return TaskDispatchOutcome(
                handled=True,
                status="needs_input",
                response_text="任务恢复缺少有效的两期 Excel 附件，请重新上传或关联授权附件后再继续。",
                task=task,
                missing_info=["缺少 2 份已授权的 Excel 附件"],
                stop_reason="缺少有效附件输入",
            )
        if attachment_ids and attachment_ids != task.attachment_ids:
            self._bind_task_attachments(task.task_id, user_id=user_id, attachment_ids=[r.id for r in excel_records[:2]])

        return self._run_monthly_workflow(
            task_id=task.task_id,
            user_id=user_id,
            session_id=eff_session,
            run_id=run_id or f"ask-task-{uuid.uuid4().hex[:10]}",
            excel_records=excel_records[:2],
            stop_after_step=stop_after_step,
            inject_missing_column=inject_missing_column,
            inject_wrong_total=inject_wrong_total,
            inject_unread_sheets=inject_unread_sheets,
            inject_unreadable_excel=inject_unreadable_excel,
            inject_missing_conclusion_first_draft=inject_missing_conclusion_first_draft,
            inject_persistent_defect=inject_persistent_defect,
            crash_after_excel_write_before_receipt=crash_after_excel_write_before_receipt,
            output_columns=output_columns,
            emit_status=emit_status,
            emit_delta=emit_delta,
            cancellation_check=cancellation_check,
        )

    def automation_input_versions(self, plan: AutomationPlan) -> dict[str, str]:
        records = self._resolve_authorized_excel_attachments(
            user_id=plan.user_id, session_id=None, attachment_ids=list(plan.template.input_sources or []),
        )
        versions = {}
        for record in records:
            try:
                versions[record.id] = _sha256_file(Path(record.storage_path))
            except OSError:
                continue
        return versions

    def build_automation_runner(self) -> Callable[[AutomationPlan, AutomationDelivery, str], ExecutionOutcome]:
        """构造供 AutomationExecutor 使用的真实执行回调（复用 R09/R10，绝不虚构成功）。"""

        def _run_plan(plan: AutomationPlan, delivery: AutomationDelivery, task_id: str) -> ExecutionOutcome:
            if not is_supported_monthly_report_query(plan.template.goal) or plan.template.acceptance_criteria:
                return ExecutionOutcome(status="failed", error_message="当前只支持两期月报差额对比，无法核实其他目标或自定义验收项。")
            sources = list(plan.template.input_sources or [])
            if not sources:
                return ExecutionOutcome(
                    status="failed",
                    error_message="缺少已授权的输入工作簿（input_sources 为空），已拒绝生成模拟结果。",
                )
            # 解析用户已授权的附件（不接受未授权的宿主机路径）
            excel_records = self._resolve_authorized_excel_attachments(
                user_id=plan.user_id,
                session_id=None,
                attachment_ids=sources,
            )
            if len(excel_records) != 2 or len(sources) != 2:
                return ExecutionOutcome(
                    status="failed",
                    error_message=(
                        f"输入附件不足或不可读取（需要恰好 2 份授权 Excel 附件，实际可用 {len(excel_records)} 份）。"
                    ),
                )
            session = f"automation:{plan.plan_id}"
            sub_task, _ = self.task_store.create_or_dedupe_task(
                user_id=plan.user_id, session_id=session, project_id=plan.project_id,
                original_goal=plan.template.goal, parent_task_id=task_id,
                steps=build_monthly_report_steps(),
                client_request_id=f"auto-wf:{plan.plan_id}:{delivery.trigger_key}",
                budget=TaskBudget(max_tool_calls=plan.template.max_tool_calls, max_replans=2),
            )
            if sub_task.status == "queued":
                self._bind_task_attachments(sub_task.task_id, user_id=plan.user_id, attachment_ids=sources)
            outcome = self._run_monthly_workflow(
                task_id=sub_task.task_id, user_id=plan.user_id, session_id=session,
                run_id=f"auto-{delivery.delivery_id}", excel_records=excel_records,
                cancellation_check=lambda: self.task_store.get_task(task_id, user_id=plan.user_id).cancel_requested,
            )
            wf_res = outcome.workflow_result
            if not wf_res:
                return ExecutionOutcome(status="failed", error_message=outcome.response_text)
            if wf_res.status != TASK_STATUS_COMPLETED or not wf_res.excel_artifact_id:
                return ExecutionOutcome(
                    status="failed",
                    error_message=wf_res.task.blocker or "月报工作流执行或独立复核未通过。",
                )
            return ExecutionOutcome(
                status="completed",
                summary=f"月报对比完成：总差额 {wf_res.total_diff:+.2f} 元（{len(wf_res.diffs)} 个部门）",
                artifact_id=wf_res.excel_artifact_id,
                normalized_content={
                    "diffs": wf_res.diffs,
                    "total_diff": wf_res.total_diff,
                    "conclusions": wf_res.conclusions,
                },
            )

        return _run_plan

    def _run_monthly_workflow(
        self,
        *,
        task_id: str,
        user_id: str,
        session_id: str,
        run_id: str,
        excel_records: list[AttachmentRecord],
        stop_after_step: str | None = None,
        inject_missing_column: bool = False,
        inject_wrong_total: bool = False,
        inject_unread_sheets: list[str] | None = None,
        inject_unreadable_excel: bool = False,
        inject_missing_conclusion_first_draft: bool = False,
        inject_persistent_defect: bool = False,
        crash_after_excel_write_before_receipt: bool = False,
        output_columns: list[str] | None = None,
        emit_status: Callable[[dict[str, Any]], None] | None = None,
        emit_delta: Callable[[str], None] | None = None,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> TaskDispatchOutcome:
        def progress(step):
            if emit_status:
                active = self.task_store.get_task(task_id, user_id=user_id)
                emit_status(dict(task_id=task_id, run_id=run_id, phase="executing", current_action=step,
                                 goal_summary=active.original_goal, completed_steps=[
                                     s.step_id for s in active.steps if s.status=="completed"],
                                 evidence_summaries=[], active_constraints=active.active_requirements,
                                 blocker=active.blocker, next_action=active.next_action, updated_at=active.updated_at,
                                 budget=dict(tool_calls=active.budget.used_tool_calls, tool_call_limit=active.budget.max_tool_calls)))

        def permission(action):
            task = self.task_store.get_task(task_id, user_id=user_id)
            if task.attachment_ids and task.attachment_ids != [r.id for r in excel_records]:
                return False, "输入绑定已变更，请按最新输入继续。"
            if task.project_id and (not self.project_access_checker or not self.project_access_checker(user_id, task.project_id)):
                return False, "项目权限已撤销。"
            for original in excel_records:
                try:
                    live = self.attachment_service.get(original.id, user_id=user_id, session_id=original.session_id)
                except (OSError, ValueError, KeyError):
                    return False, "输入附件授权已失效。"
                if live.storage_path != original.storage_path:
                    return False, "输入附件位置已变更，请重新确认。"
            return True, None

        ws_root = self.workspace_root_resolver(user_id)
        ws_root.mkdir(parents=True, exist_ok=True)
        runner = MonthlyReportWorkflowRunner(
            task_store=self.task_store,
            artifact_service=self.artifact_service,
            workspace_root=ws_root,
        )
        inputs = MonthlyReportInput(
            period_a_label=Path(excel_records[0].filename).stem,
            period_b_label=Path(excel_records[1].filename).stem,
            period_a_path=Path(excel_records[0].storage_path),
            period_b_path=Path(excel_records[1].storage_path),
            output_columns=output_columns,
        )
        def register_versions(wf_res):
            if self.deliverable_version_store is None:
                return
            logical_id = f"deliv-{session_id}-{task_id}"
            for draft_ref in wf_res.draft_artifact_ids:
                try:
                    if draft_ref.startswith("draft-file:"):
                        draft_p = ws_root / draft_ref.removeprefix("draft-file:")
                        if draft_p.is_file():
                            self.deliverable_version_store.save_version(
                                logical_id,
                                filename=draft_p.name,
                                content=draft_p.read_bytes(),
                                run_id=run_id,
                                note="首次生成未通过复核的草稿",
                                user_id=user_id,
                                session_id=session_id,
                                source_task_id=task_id, project_id=wf_res.task.project_id,
                                verification_status="failed",
                            )
                    else:
                        d_raw, d_rec = self.artifact_service.download_content(draft_ref, user_id=user_id)
                        self.deliverable_version_store.save_version(
                            logical_id,
                            filename=d_rec.filename,
                            content=d_raw,
                            run_id=run_id,
                            note="首次生成未通过复核的草稿",
                            user_id=user_id,
                            session_id=session_id,
                            source_task_id=task_id, project_id=wf_res.task.project_id,
                            artifact_id=draft_ref,
                            verification_status="failed",
                        )
                except Exception as exc:
                    raise TaskConflictError("版本登记失败，请检查存储和归属。") from exc
            if wf_res.excel_path and wf_res.excel_path.is_file():
                try:
                    self.deliverable_version_store.save_version(
                        logical_id,
                        filename=wf_res.excel_path.name,
                        content=wf_res.excel_path.read_bytes(),
                        run_id=run_id,
                        note=f"月报差额汇总（总差额 {wf_res.total_diff:+.2f} 元）",
                        user_id=user_id,
                        session_id=session_id,
                        source_task_id=task_id, project_id=wf_res.task.project_id,
                        artifact_id=wf_res.excel_artifact_id,
                        verification_status="passed" if wf_res.verification_passed else "failed",
                    )
                except Exception as exc:
                    raise TaskConflictError("版本登记失败，请检查存储和归属。") from exc

        wf_res = runner.run_task(
            register_versions=register_versions,
            task_id=task_id,
            user_id=user_id,
            inputs=inputs, progress=progress, permission_checker=permission, cancellation_check=cancellation_check,
            worker_id=f"chat-wf-{uuid.uuid4().hex[:8]}",
            run_id=run_id,
            stop_after_step=stop_after_step,
            crash_after_excel_write_before_receipt=crash_after_excel_write_before_receipt,
            inject_missing_column=inject_missing_column,
            inject_wrong_total=inject_wrong_total,
            inject_unread_sheets=inject_unread_sheets,
            inject_unreadable_excel=inject_unreadable_excel,
            inject_missing_conclusion_first_draft=inject_missing_conclusion_first_draft,
            inject_persistent_defect=inject_persistent_defect,
        )

        # 检查并分离未混入当前任务的独立排队问题（kind="queue"）
        queued_followups = [
            {"instruction_id": inst.instruction_id, "content": inst.content, "status": inst.status}
            for inst in wf_res.task.instructions
            if inst.kind == "queue" and inst.status == "pending"
        ]

        if wf_res.status == TASK_STATUS_COMPLETED:
            for item in queued_followups:
                key = (task_id, user_id, item["instruction_id"])
                if not self.followup_handler or not self.task_store.advance_followup(*key, "pending", "running"):
                    continue
                try:
                    item["answer"] = self.followup_handler(wf_res.task, item)
                    item["status"] = "applied"
                except Exception:
                    item["status"] = "failed"
                self.task_store.advance_followup(*key, "running", item["status"], item.get("answer"))
            wf_res.task = self.task_store.get_task(task_id, user_id=user_id)
            lines = [
                f"已完成两期月报对比并经独立复核通过（任务编号：`{task_id}`，总差额：**{wf_res.total_diff:+.2f} 元**）。",
                "",
                "### 核心结论",
            ]
            for idx, item in enumerate(wf_res.conclusions, start=1):
                lines.append(f"{idx}. {item}")
            if wf_res.excel_artifact_id:
                lines.append(f"\n交付文件已生成并校验通过，产物编号：`{wf_res.excel_artifact_id}`。")
            if wf_res.invalidation_reasons:
                lines.append("\n重算说明：" + "；".join(wf_res.invalidation_reasons))
            for item in queued_followups:
                if item["status"] == "applied":
                    lines.extend(["", "### 独立追问", item["content"], item["answer"]])
                elif item["status"] == "failed":
                    lines.append("排队问题未能回答，请单独重试。")
            response_text = "\n".join(lines)
            if emit_delta:
                emit_delta(response_text)
            return TaskDispatchOutcome(
                handled=True,
                status="success",
                response_text=response_text,
                task=wf_res.task,
                workflow_result=wf_res,
                artifact_ids=[wf_res.excel_artifact_id] if wf_res.excel_artifact_id else [],
                stop_reason="月报工作流已完成并通过独立复核",
                queued_followups=queued_followups,
            )

        if wf_res.status in {"running", "queued", "cancelled"}:
            return TaskDispatchOutcome(handled=True, status=wf_res.status, task=wf_res.task,
                                       response_text=f"任务状态为 {wf_res.status}。", deduped=True)
        if wf_res.status == "paused":
            response_text = f"月报任务 `{task_id}` 已暂停（已完成步骤：{', '.join(wf_res.executed_steps)}），可修订要求或换版输入后继续。"
            if emit_delta:
                emit_delta(response_text)
            return TaskDispatchOutcome(
                handled=True,
                status="needs_input",
                response_text=response_text,
                task=wf_res.task,
                workflow_result=wf_res,
                stop_reason="任务已暂停等待继续",
                queued_followups=queued_followups,
            )

        if wf_res.status == "needs_verification":
            response_text = f"月报任务 `{task_id}` 暂停在待核实状态：{wf_res.task.blocker or '外部写操作状态待确认'}"
            if emit_delta:
                emit_delta(response_text)
            return TaskDispatchOutcome(
                handled=True,
                status="needs_verification",
                response_text=response_text,
                task=wf_res.task,
                workflow_result=wf_res,
                stop_reason=wf_res.task.blocker or "待核实",
                queued_followups=queued_followups,
            )

        response_text = (
            f"月报任务 `{task_id}` 未通过验收，未标记完成。\n"
            f"失败原因：{wf_res.task.blocker or '；'.join(wf_res.missing_deliverables)}\n"
            f"建议下一步：{wf_res.task.next_action or '补齐缺失数据或修正输入后重试失败步骤。'}"
        )
        if emit_delta:
            emit_delta(response_text)
        return TaskDispatchOutcome(
            handled=True,
            status="error",
            response_text=response_text,
            task=wf_res.task,
            workflow_result=wf_res,
            missing_info=list(wf_res.missing_deliverables),
            stop_reason=wf_res.task.blocker or "验收未通过",
            queued_followups=queued_followups,
        )

    def _resolve_authorized_attachments(
        self,
        *,
        user_id: str,
        session_id: str | None,
        attachment_ids: list[str],
    ) -> list[AttachmentRecord]:
        resolved: list[AttachmentRecord] = []
        seen: set[str] = set()
        for aid in attachment_ids:
            if not aid or aid in seen:
                continue
            seen.add(aid)
            try:
                rec = self.attachment_service.get(aid, user_id=user_id, session_id=session_id)
            except Exception:
                continue
            if Path(rec.storage_path).is_file():
                resolved.append(rec)
        return resolved

    def _resolve_authorized_excel_attachments(
        self,
        *,
        user_id: str,
        session_id: str | None,
        attachment_ids: list[str],
    ) -> list[AttachmentRecord]:
        return [
            rec
            for rec in self._resolve_authorized_attachments(
                user_id=user_id,
                session_id=session_id,
                attachment_ids=attachment_ids,
            )
            if rec.suffix.lower() == ".xlsx"
        ]

    def _format_completed_team_response(self, task: TaskRecord) -> str:
        ev_count = len(task.evidence_catalog)
        member_names = ", ".join(dict.fromkeys(m.display_name for m in task.member_runs)) or "协作团队"
        return f"协作任务 `{task.task_id}` 已完成（参与成员：{member_names}，已核验依据 {ev_count} 条）。"

    def _bind_task_attachments(self, task_id: str, *, user_id: str, attachment_ids: list[str]) -> None:
        self.task_store.bind_inputs(task_id, user_id=user_id, attachment_ids=attachment_ids)

    def _read_bound_attachments(self, task: TaskRecord) -> list[str]:
        return task.attachment_ids or next(
            (s.output_data.get("bound_attachment_ids", []) for s in task.steps if s.step_id=="read_reports"), [])

    def _outcome_from_existing_completed_task(self, task: TaskRecord, *, deduped: bool) -> TaskDispatchOutcome:
        emit_step = next((s for s in task.steps if s.step_id == "emit_deliverable"), None)
        art_ids = list(emit_step.artifact_ids) if emit_step else []
        return TaskDispatchOutcome(
            handled=True,
            status="success",
            response_text=self._format_completed_response(task),
            task=task,
            deduped=deduped,
            artifact_ids=art_ids,
            stop_reason="幂等命中已完成任务",
        )

    def _format_completed_response(self, task: TaskRecord) -> str:
        emit_step = next((s for s in task.steps if s.step_id == "emit_deliverable"), None)
        conclusions = list((emit_step.output_data or {}).get("conclusions") or []) if emit_step else []
        art_id = (emit_step.output_data or {}).get("artifact_id") if emit_step else None
        lines = [f"月报任务 `{task.task_id}` 已完成。"]
        for idx, c in enumerate(conclusions, start=1):
            lines.append(f"{idx}. {c}")
        if art_id:
            lines.append(f"\n产物编号：`{art_id}`")
        return "\n".join(lines)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
