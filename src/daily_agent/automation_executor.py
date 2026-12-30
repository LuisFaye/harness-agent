"""阶段 3 通用自动化执行器：权限复检、对接阶段 2 任务存储、有限重试、条件静默与通知中心（C2/C3/C4）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from typing import Any, Callable
import uuid

from daily_agent.automation_models import (
    AutomationDelivery,
    AutomationNotification,
    AutomationPlan,
    NOTIFY_CHANGE_ONLY,
)
from daily_agent.automation_store import AutomationStore
from daily_agent.s1_execution_policy import DECISION_RETRY_READ, S1ExecutionPolicy
from daily_agent.task_models import (
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_NEEDS_VERIFICATION,
    TASK_STATUS_WAITING_CONFIRMATION,
    TaskBudget,
    TaskStep,
)
from daily_agent.task_store import TaskStore


class AutomationUnavailableError(RuntimeError):
    """自动化真实执行服务未就绪或指定触发方式已停用（R01/R11）。"""

    def __init__(self, message: str, *, code: str = "automation_executor_unavailable") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ExecutionOutcome:
    """自动化单次执行的内部返回结果。"""

    status: str  # completed | failed | waiting_confirmation | timeout | needs_verification
    summary: str = ""
    error_message: str | None = None
    artifact_id: str | None = None
    content_hash: str | None = None
    normalized_content: Any | None = None
    confirmation_summary: str | None = None
    external_result_id: str | None = None


PermissionChecker = Callable[[str, AutomationPlan], tuple[bool, str | None]]
ArtifactAccessChecker = Callable[[str, str], bool]
RunnerCallback = Callable[[AutomationPlan, AutomationDelivery, str], ExecutionOutcome]


def _default_permission_checker(user_id: str, plan: AutomationPlan) -> tuple[bool, str | None]:
    if plan.user_id != user_id:
        return False, "当前用户不是该计划所有者"
    if plan.project_id:
        return False, "项目权限来源未就绪，已拒绝执行受限项目计划"
    if plan.template.required_permissions:
        return False, "权限校验来源未就绪，已拒绝执行声明了受限权限的计划"
    return True, None


def _fail_closed_artifact_access_checker(user_id: str, artifact_id: str) -> bool:
    del user_id, artifact_id
    return False


class AutomationExecutor:
    """将通用自动化触发统一接入阶段 2 任务、S1 有限重试、实时权限复检与站内通知中心。"""

    def __init__(
        self,
        *,
        automation_store: AutomationStore,
        task_store: TaskStore,
        permission_checker: PermissionChecker | None = None,
        artifact_access_checker: ArtifactAccessChecker | None = None,
        runner_callback: RunnerCallback | None = None,
        artifact_service: Any | None = None,
        project_store: Any | None = None,
        governance_manager: Any | None = None,
        input_version_resolver: Callable[[AutomationPlan], dict[str, str]] | None = None,
        max_transient_retries: int = 1,
    ) -> None:
        self.automation_store = automation_store
        self.task_store = task_store
        self.artifact_service = artifact_service
        self.project_store = project_store
        self.governance_manager = governance_manager
        self._explicit_artifact_checker = artifact_access_checker
        self.permission_checker = permission_checker or self._build_default_permission_checker()
        self.artifact_access_checker = artifact_access_checker or self._build_default_artifact_checker()
        self.input_version_resolver = input_version_resolver
        self.runner_callback = runner_callback
        self.max_transient_retries = max(0, int(max_transient_retries))

    @property
    def is_ready(self) -> bool:
        return self.runner_callback is not None

    def _build_default_permission_checker(self) -> PermissionChecker:
        def _check(user_id: str, plan: AutomationPlan) -> tuple[bool, str | None]:
            if plan.user_id != user_id:
                return False, "当前用户不是该计划所有者"
            if plan.project_id:
                if self.project_store is None:
                    return False, "项目权限来源不可用，已拒绝执行项目计划"
                try:
                    self.project_store.get_project(plan.project_id, user_id=user_id)
                except Exception:
                    return False, "项目访问权限已撤销或当前用户非项目成员"
            if plan.template.allowed_tools:
                if self.governance_manager is not None:
                    for tool_id in plan.template.allowed_tools:
                        ok, reason = self.governance_manager.check_tool_invocation(
                            user_id=user_id,
                            project_id=plan.project_id,
                            task_id=None,
                            tool_id=tool_id,
                        )
                        if not ok:
                            return False, reason or f"工具 {tool_id} 未获授权或已撤权"
            if plan.template.required_permissions:
                if self.governance_manager is None:
                    return False, "权限校验来源不可用，已拒绝放行受限操作"
                for perm in plan.template.required_permissions:
                    ok, reason = self.governance_manager.check_tool_invocation(
                        user_id=user_id,
                        project_id=plan.project_id,
                        task_id=None,
                        tool_id=perm,
                    )
                    if not ok:
                        return False, reason or f"所需权限 {perm} 已撤销或未授权"
            return True, None

        return _check

    def _build_default_artifact_checker(self) -> ArtifactAccessChecker:
        if self.artifact_service is None:
            return _fail_closed_artifact_access_checker

        def _check(user_id: str, artifact_id: str) -> bool:
            if not user_id or not artifact_id:
                return False
            try:
                raw, _rec = self.artifact_service.download_content(artifact_id, user_id=user_id)
                return bool(raw is not None)
            except Exception:
                return False

        return _check

    def _require_runner(self) -> RunnerCallback:
        if self.runner_callback is None:
            raise AutomationUnavailableError(
                "自动化真实执行服务尚未就绪（未绑定可执行工作流/任务运行器），已拒绝返回模拟成功。",
                code="automation_executor_unavailable",
            )
        return self.runner_callback

    def scan_and_execute_due(
        self,
        *,
        now_utc: datetime | None = None,
        worker_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """扫描到期计划并执行，返回本次已处理列表并更新真实调度心跳（R11）。"""
        self._require_runner()
        eff_worker = worker_id or f"scheduler-{uuid.uuid4().hex[:8]}"
        claimed = self.automation_store.claim_due_triggers(now_utc=now_utc)
        results: list[dict[str, Any]] = []
        last_err: str | None = None
        for plan, delivery in claimed:
            res = self.execute_delivery(plan, delivery, now_utc=now_utc)
            results.append(res)
            if res.get("status") == "failed" and res.get("error_message"):
                last_err = str(res["error_message"])
        self.automation_store.record_scheduler_heartbeat(
            worker_id=eff_worker,
            scanned_count=len(results),
            last_error=last_err,
            now_utc=now_utc,
        )
        return results

    def confirmation_args(self, plan, delivery):
        args = {"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key,
                "project_id": plan.project_id, "template": plan.template.to_dict()}
        if self.input_version_resolver:
            args["input_versions"] = self.input_version_resolver(plan)
        return args

    def resolve_pending(self, task, ticket):
        plan_id = task.session_id.removeprefix("automation:")
        plan = self.automation_store.get_plan(plan_id, user_id=task.user_id)
        ok, reason = self.permission_checker(task.user_id, plan)
        if not ok:
            raise PermissionError(reason or "自动化权限已失效。")
        delivery = next((d for d in plan.deliveries if d.task_id == task.task_id
                         and d.status == "waiting_confirmation"), None)
        if not delivery or delivery.confirmation_id != ticket.confirmation_id or ticket.target != plan.template.template_id:
            raise PermissionError("确认关联的投递不存在或已经变更。")
        return plan, delivery

    def resume_delivery(self, plan, delivery, *, approved):
        if approved:
            return self.execute_delivery(plan, delivery)
        self.automation_store.update_delivery_result(
            plan.plan_id, delivery.delivery_id, task_id=delivery.task_id, status="cancelled",
            summary="用户拒绝执行", notified=False,
        )

    def trigger_manual(
        self,
        plan_id: str,
        *,
        user_id: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """手动执行：独立记账，不推迟下次定时计划（C2）；未绑定真实执行器时直接拒绝（R01）。"""
        self._require_runner()
        plan, delivery = self.automation_store.register_manual_delivery(plan_id, user_id=user_id, now_utc=now_utc)
        return self.execute_delivery(plan, delivery, now_utc=now_utc)

    def handle_event(
        self,
        *,
        user_id: str,
        event_type: str,
        event_id: str,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """事件/Webhook 触发：按 event_id 严格去重，重复上传事件仅执行一次（C3）。"""
        self._require_runner()
        claimed = self.automation_store.claim_event_trigger(
            user_id=user_id,
            event_type=event_type,
            event_id=event_id,
            now_utc=now_utc,
        )
        return [self.execute_delivery(plan, delivery, now_utc=now_utc) for plan, delivery in claimed]

    def execute_delivery(
        self,
        plan: AutomationPlan,
        delivery: AutomationDelivery,
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        runner = self._require_runner()
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        prev_artifact_id = plan.last_artifact_id
        prev_fingerprint = plan.last_result_fingerprint

        # 1) 执行前实时复检权限（不复制创建时的临时授权，R02/C3）
        allowed, deny_reason = self.permission_checker(plan.user_id, plan)
        if not allowed:
            msg = deny_reason or "权限已撤销或未获授权，已停止执行。"
            self.automation_store.update_delivery_result(
                plan.plan_id,
                delivery.delivery_id,
                status="denied",
                summary=msg,
                error_message=msg,
                notified=True,
                now_utc=now,
            )
            notif = self._emit_notification(
                plan=plan,
                delivery=delivery,
                task_id=None,
                status="denied",
                title=f"计划「{plan.name}」因权限变更已停止",
                summary=msg,
                error_message=msg,
                current_artifact_id=None,
                previous_artifact_id=prev_artifact_id,
                now_utc=now,
            )
            return {
                "plan_id": plan.plan_id,
                "delivery_id": delivery.delivery_id,
                "task_id": None,
                "status": "denied",
                "error_message": msg,
                "notification_id": notif.notification_id,
            }

        # 2) 对接阶段 2 任务存储（同一 plan_id + trigger_key 幂等去重；每次分配唯一 worker_id，领取失败立即停止 R07）
        client_req_id = f"auto:{plan.plan_id}:{delivery.trigger_key}"
        task_rec, _ = self.task_store.create_or_dedupe_task(
            user_id=plan.user_id,
            session_id=f"automation:{plan.plan_id}",
            project_id=plan.project_id,
            original_goal=plan.template.goal,
            active_requirements=list(plan.template.acceptance_criteria or [plan.template.goal]),
            steps=[TaskStep(step_id="run_template", title=plan.template.name)],
            budget=TaskBudget(max_tool_calls=plan.template.max_tool_calls),
            client_request_id=client_req_id,
        )
        worker_id = f"automation-worker-{uuid.uuid4().hex[:10]}"
        claimed_pair = self.task_store.claim_task(task_rec.task_id, user_id=plan.user_id, worker_id=worker_id)
        if claimed_pair is None:
            # 领取失败严禁借用旧 lease_token 继续执行（R07）
            current_task = self.task_store.get_task(task_rec.task_id, user_id=plan.user_id)
            return {
                "plan_id": plan.plan_id,
                "delivery_id": delivery.delivery_id,
                "task_id": task_rec.task_id,
                "status": "skipped_unclaimable",
                "task_status": current_task.status,
                "attempts": 0,
                "notified": False,
                "notification_id": None,
            }
        _, lease_token = claimed_pair

        # 3) 若模板要求人工确认，则直接挂起至 waiting_confirmation（C3）
        confirmed = any(t.status == "confirmed" and t.step_id == "run_template"
                        and t.plan_version == task_rec.plan_version and t.target == plan.template.template_id
                        for t in task_rec.confirmations)
        if plan.template.requires_confirmation and not confirmed:
            ticket = self.task_store.issue_confirmation(
                task_rec.task_id,
                user_id=plan.user_id,
                lease_token=lease_token,
                step_id="run_template",
                target=plan.template.template_id,
                args_summary=self.confirmation_args(plan, delivery),
                auth_scope="automation:execute",
                summary=f"确认执行自动化计划「{plan.name}」",
            )
            msg = f"等待确认后继续执行（确认编号：{ticket.confirmation_id}）"
            self.automation_store.update_delivery_result(
                plan.plan_id,
                delivery.delivery_id,
                status="waiting_confirmation",
                confirmation_id=ticket.confirmation_id,
                task_id=task_rec.task_id,
                summary=msg,
                notified=True,
                now_utc=now,
            )
            notif = self._emit_notification(
                plan=plan,
                delivery=delivery,
                task_id=task_rec.task_id,
                status="waiting_confirmation",
                title=f"计划「{plan.name}」等待您的确认",
                summary=msg,
                current_artifact_id=None,
                previous_artifact_id=prev_artifact_id,
                now_utc=now,
            )
            return {
                "plan_id": plan.plan_id,
                "delivery_id": delivery.delivery_id,
                "task_id": task_rec.task_id,
                "status": "waiting_confirmation",
                "confirmation_id": ticket.confirmation_id,
                "notification_id": notif.notification_id,
            }

        # 4) 执行模板并配合 S1 策略处理读写分类、回执核实与短暂超时有限重试（R07/C3）
        op_type = plan.template.operation_type if plan.template.operation_type in {"read", "write"} else "write"
        write_op_id = f"auto-write:{plan.plan_id}:{delivery.trigger_key}"
        if op_type == "write":
            fresh_task = self.task_store.get_task(task_rec.task_id, user_id=plan.user_id)
            existing_rcpt = next((r for r in fresh_task.receipts if r.operation_id == write_op_id), None)
            if existing_rcpt is not None:
                if existing_rcpt.status == "committed":
                    self.task_store.finish_task(
                        task_rec.task_id,
                        user_id=plan.user_id,
                        lease_token=lease_token,
                        status=TASK_STATUS_COMPLETED,
                    )
                    return {
                        "plan_id": plan.plan_id,
                        "delivery_id": delivery.delivery_id,
                        "task_id": task_rec.task_id,
                        "status": "completed",
                        "attempts": 0,
                        "reused_receipt": True,
                        "artifact_id": existing_rcpt.result_id,
                        "notification_id": None,
                    }
                # 回执存在但状态未确认 -> 停在 needs_verification，绝不盲目重放写操作（R07）
                self.task_store.finish_task(
                    task_rec.task_id,
                    user_id=plan.user_id,
                    lease_token=lease_token,
                    status=TASK_STATUS_NEEDS_VERIFICATION,
                    blocker="写操作回执未确认，禁止重复执行，请人工核实。",
                )
                self.automation_store.update_delivery_result(
                    plan.plan_id,
                    delivery.delivery_id,
                    status="needs_verification",
                    task_id=task_rec.task_id,
                    summary="写操作结果待核实，未重复执行",
                    error_message="写操作回执未确认，禁止重复执行",
                    notified=True,
                    now_utc=now,
                )
                return {
                    "plan_id": plan.plan_id,
                    "delivery_id": delivery.delivery_id,
                    "task_id": task_rec.task_id,
                    "status": "needs_verification",
                    "attempts": 0,
                    "error_message": "写操作回执未确认，禁止重复执行",
                    "notification_id": None,
                }
            self.task_store.register_receipt(
                task_rec.task_id,
                user_id=plan.user_id,
                lease_token=lease_token,
                step_id="run_template",
                operation_id=write_op_id,
                operation_type="write",
                target=plan.template.template_id,
                args_summary={"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key},
                status="prepared",
            )

        policy = S1ExecutionPolicy(
            max_tool_calls=max(2, self.max_transient_retries + 2),
            max_transient_retries=self.max_transient_retries if op_type == "read" else 0,
        )
        attempts = 0
        outcome = ExecutionOutcome(status="failed", error_message="未执行")
        while True:
            # 调用前二次核验执行权与权限（R02/R07）
            if not self.task_store.verify_active_lease(task_rec.task_id, user_id=plan.user_id, lease_token=lease_token):
                outcome = ExecutionOutcome(status="failed", error_message="任务执行权已失效或已取消，已中止执行")
                break
            recheck_ok, recheck_reason = self.permission_checker(plan.user_id, plan)
            if not recheck_ok:
                outcome = ExecutionOutcome(status="denied", error_message=recheck_reason or "执行前权限已撤销")
                break

            decision = policy.decide(
                tool_name=f"template:{plan.template.template_id}",
                arguments={"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key},
                operation_type=op_type,
            )
            if decision.action not in {"execute", DECISION_RETRY_READ}:
                break
            attempts += 1
            try:
                outcome = runner(plan, delivery, task_rec.task_id)
            except TimeoutError:
                outcome = ExecutionOutcome(status="timeout", error_message="执行超时，需核实结果。")
            except Exception:
                outcome = ExecutionOutcome(status="failed", error_message="执行器发生异常，请检查任务记录。")
            if outcome.status == "timeout":
                policy.record_outcome(
                    tool_name=f"template:{plan.template.template_id}",
                    arguments={"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key},
                    operation_type=op_type,
                    status="timeout",
                    result_summary=outcome.error_message or "timeout",
                )
                if op_type == "write":
                    # 写操作超时后结果未知，转待核实，不自动重试（R07）
                    outcome = ExecutionOutcome(
                        status="needs_verification",
                        error_message=outcome.error_message or "写操作超时且结果未知，已暂停待核实，禁止自动重试",
                    )
                    break
                continue
            policy.record_outcome(
                tool_name=f"template:{plan.template.template_id}",
                arguments={"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key},
                operation_type=op_type,
                status="success" if outcome.status == "completed" else "error",
                result_summary=outcome.summary or outcome.error_message or "",
            )
            break

        if outcome.status == "needs_verification":
            if op_type == "write":
                self.task_store.update_receipt(
                    task_rec.task_id,
                    user_id=plan.user_id,
                    lease_token=lease_token,
                    operation_id=write_op_id,
                    status="unverified",
                )
            err = outcome.error_message or "外部写操作结果待核实"
            self.task_store.finish_task(
                task_rec.task_id,
                user_id=plan.user_id,
                lease_token=lease_token,
                status=TASK_STATUS_NEEDS_VERIFICATION,
                blocker=err,
            )
            self.automation_store.update_delivery_result(
                plan.plan_id,
                delivery.delivery_id,
                status="needs_verification",
                task_id=task_rec.task_id,
                summary=err,
                error_message=err,
                notified=True,
                now_utc=now,
            )
            notif = self._emit_notification(
                plan=plan,
                delivery=delivery,
                task_id=task_rec.task_id,
                status="needs_verification",
                title=f"计划「{plan.name}」结果待人工核实",
                summary=err,
                error_message=err,
                current_artifact_id=None,
                previous_artifact_id=prev_artifact_id,
                now_utc=now,
            )
            return {
                "plan_id": plan.plan_id,
                "delivery_id": delivery.delivery_id,
                "task_id": task_rec.task_id,
                "status": "needs_verification",
                "attempts": attempts,
                "error_message": err,
                "notification_id": notif.notification_id,
            }

        if outcome.status == "waiting_confirmation":
            self.task_store.finish_task(
                task_rec.task_id,
                user_id=plan.user_id,
                lease_token=lease_token,
                status=TASK_STATUS_WAITING_CONFIRMATION,
                blocker=outcome.confirmation_summary or "等待人工确认",
            )
            self.automation_store.update_delivery_result(
                plan.plan_id,
                delivery.delivery_id,
                status="waiting_confirmation",
                task_id=task_rec.task_id,
                summary=outcome.summary or "等待人工确认",
                notified=True,
                now_utc=now,
            )
            notif = self._emit_notification(
                plan=plan,
                delivery=delivery,
                task_id=task_rec.task_id,
                status="waiting_confirmation",
                title=f"计划「{plan.name}」等待确认",
                summary=outcome.confirmation_summary or outcome.summary or "需要用户确认后继续",
                current_artifact_id=outcome.artifact_id,
                previous_artifact_id=prev_artifact_id,
                now_utc=now,
            )
            return {
                "plan_id": plan.plan_id,
                "delivery_id": delivery.delivery_id,
                "task_id": task_rec.task_id,
                "status": "waiting_confirmation",
                "attempts": attempts,
                "notification_id": notif.notification_id,
            }

        # 4.5) 完成前产物核验：文件型任务必须有真实可读且归属当前用户的产物（R01）
        if outcome.status == "completed":
            if plan.template.expects_artifact and not outcome.artifact_id:
                outcome = ExecutionOutcome(
                    status="failed",
                    error_message="文件型计划未产生可验证的真实产物文件，拒绝标记完成。",
                )
            elif outcome.artifact_id and (self.artifact_service is not None or self._explicit_artifact_checker is not None):
                if not self.artifact_access_checker(plan.user_id, outcome.artifact_id):
                    outcome = ExecutionOutcome(
                        status="failed",
                        error_message=f"产物 {outcome.artifact_id} 不存在、不可读取或无权访问，拒绝标记完成。",
                    )

        if outcome.status != "completed":
            err = outcome.error_message or "执行失败或工具超时"
            final_delivery_status = "denied" if outcome.status == "denied" else "failed"
            if op_type == "write":
                self.task_store.update_receipt(
                    task_rec.task_id,
                    user_id=plan.user_id,
                    lease_token=lease_token,
                    operation_id=write_op_id,
                    status="failed",
                )
            if self.task_store.verify_active_lease(task_rec.task_id, user_id=plan.user_id, lease_token=lease_token):
                self.task_store.finish_task(
                    task_rec.task_id,
                    user_id=plan.user_id,
                    lease_token=lease_token,
                    status=TASK_STATUS_FAILED,
                    blocker=err,
                )
            self.automation_store.update_delivery_result(
                plan.plan_id,
                delivery.delivery_id,
                status=final_delivery_status,
                task_id=task_rec.task_id,
                summary=f"尝试 {attempts} 次后失败：{err}",
                error_message=err,
                notified=True,
                now_utc=now,
            )
            notif = self._emit_notification(
                plan=plan,
                delivery=delivery,
                task_id=task_rec.task_id,
                status=final_delivery_status,
                title=f"计划「{plan.name}」执行失败",
                summary=f"经 {attempts} 次尝试仍未完成",
                error_message=err,
                current_artifact_id=None,
                previous_artifact_id=prev_artifact_id,
                now_utc=now,
            )
            return {
                "plan_id": plan.plan_id,
                "delivery_id": delivery.delivery_id,
                "task_id": task_rec.task_id,
                "status": final_delivery_status,
                "attempts": attempts,
                "error_message": err,
                "notification_id": notif.notification_id,
            }

        # 5) 执行成功：仅根据实际结果内容或规范化业务字段计算指纹，不纳入触发时间或随机编号（R01/C4）
        if op_type == "write":
            self.task_store.update_receipt(
                task_rec.task_id,
                user_id=plan.user_id,
                lease_token=lease_token,
                operation_id=write_op_id,
                status="committed",
                result_id=outcome.external_result_id or outcome.artifact_id,
            )
        fp = _compute_business_result_fingerprint(outcome)
        changed = prev_fingerprint is None or fp != prev_fingerprint
        diff_summary = (
            "首次产出结果"
            if prev_fingerprint is None
            else ("相较上次结果有更新" if changed else "与上次结果无变化")
        )
        should_notify = True if plan.notify_policy != NOTIFY_CHANGE_ONLY else changed

        self.task_store.finish_task(
            task_rec.task_id,
            user_id=plan.user_id,
            lease_token=lease_token,
            status=TASK_STATUS_COMPLETED,
        )
        self.automation_store.update_delivery_result(
            plan.plan_id,
            delivery.delivery_id,
            status="completed",
            task_id=task_rec.task_id,
            summary=outcome.summary,
            artifact_id=outcome.artifact_id,
            result_fingerprint=fp,
            diff_summary=diff_summary,
            notified=should_notify,
            result_verification="verified",
            now_utc=now,
        )

        notif_id: str | None = None
        if should_notify:
            notif = self._emit_notification(
                plan=plan,
                delivery=delivery,
                task_id=task_rec.task_id,
                status="completed",
                title=f"计划「{plan.name}」已完成",
                summary=outcome.summary,
                diff_summary=diff_summary,
                current_artifact_id=outcome.artifact_id,
                previous_artifact_id=prev_artifact_id,
                now_utc=now,
            )
            notif_id = notif.notification_id

        return {
            "plan_id": plan.plan_id,
            "delivery_id": delivery.delivery_id,
            "task_id": task_rec.task_id,
            "status": "completed",
            "attempts": attempts,
            "changed": changed,
            "notified": should_notify,
            "diff_summary": diff_summary,
            "artifact_id": outcome.artifact_id,
            "previous_artifact_id": prev_artifact_id,
            "notification_id": notif_id,
        }

    def open_notification_artifact(
        self,
        notification_id: str,
        *,
        user_id: str,
        which: str = "current",
    ) -> dict[str, Any]:
        """从通知中心打开本次或上次交付产物：严格复检实时计划权限与产物权限，撤权后禁止打开（R02/C4）。"""
        if which not in {"current", "previous"}:
            raise ValueError("参数 which 仅支持 current 或 previous。")
        notif = self.automation_store.get_notification(notification_id, user_id=user_id)
        artifact_id = notif.current_artifact_id if which == "current" else notif.previous_artifact_id
        if not artifact_id:
            raise ValueError("该通知没有关联的产物文件。")
        # 同时复检所属计划当前权限（例如项目撤权后旧通知也不得访问产物 R02）
        try:
            plan = self.automation_store.get_plan(notif.plan_id, user_id=user_id)
            perm_ok, deny_reason = self.permission_checker(user_id, plan)
            if not perm_ok:
                raise PermissionError(deny_reason or "计划或项目权限已撤销，禁止通过旧通知打开产物。")
        except PermissionError:
            raise
        except Exception:
            raise PermissionError("关联计划不存在或无权访问，禁止打开产物。")
        if not self.artifact_access_checker(user_id, artifact_id):
            raise PermissionError("产物访问权限已撤销或无权访问，禁止通过旧通知打开。")
        return {
            "notification_id": notif.notification_id,
            "which": which,
            "artifact_id": artifact_id,
            "authorized": True,
        }

    def _emit_notification(
        self,
        *,
        plan: AutomationPlan,
        delivery: AutomationDelivery,
        task_id: str | None,
        status: str,
        title: str,
        summary: str,
        diff_summary: str | None = None,
        error_message: str | None = None,
        current_artifact_id: str | None = None,
        previous_artifact_id: str | None = None,
        now_utc: datetime,
    ) -> AutomationNotification:
        notif = AutomationNotification(
            notification_id=f"ntf-{uuid.uuid4().hex[:14]}",
            user_id=plan.user_id,
            plan_id=plan.plan_id,
            plan_name=plan.name,
            delivery_id=delivery.delivery_id,
            task_id=task_id,
            status=status,
            title=title,
            summary=summary,
            diff_summary=diff_summary,
            error_message=error_message,
            current_artifact_id=current_artifact_id,
            previous_artifact_id=previous_artifact_id,
            result_verification="verified" if status == "completed" else "not_applicable",
            created_at=now_utc.isoformat(),
        )
        return self.automation_store.add_notification(notif)


def _compute_business_result_fingerprint(outcome: ExecutionOutcome) -> str:
    """根据实际结果内容或规范化业务字段计算变化检测指纹，不纳入触发时间、随机编号或产物 ID（R01）。"""
    if outcome.content_hash:
        return str(outcome.content_hash)
    if outcome.normalized_content is not None:
        import json

        serialized = json.dumps(outcome.normalized_content, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
    normalized_summary = " ".join(str(outcome.summary or "").split())
    return hashlib.sha256(normalized_summary.encode("utf-8")).hexdigest()[:16]
