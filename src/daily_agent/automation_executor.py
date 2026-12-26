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
    TASK_STATUS_WAITING_CONFIRMATION,
    TaskBudget,
    TaskStep,
)
from daily_agent.task_store import TaskStore


@dataclass
class ExecutionOutcome:
    """自动化单次执行的内部返回结果。"""

    status: str  # completed | failed | waiting_confirmation | timeout
    summary: str = ""
    error_message: str | None = None
    artifact_id: str | None = None
    content_hash: str | None = None
    confirmation_summary: str | None = None


PermissionChecker = Callable[[str, AutomationPlan], tuple[bool, str | None]]
ArtifactAccessChecker = Callable[[str, str], bool]
RunnerCallback = Callable[[AutomationPlan, AutomationDelivery, str], ExecutionOutcome]


def _default_permission_checker(user_id: str, plan: AutomationPlan) -> tuple[bool, str | None]:
    if plan.user_id != user_id:
        return False, "当前用户不是该计划所有者"
    return True, None


def _default_artifact_access_checker(user_id: str, artifact_id: str) -> bool:
    return bool(user_id and artifact_id)


def _default_runner_callback(plan: AutomationPlan, delivery: AutomationDelivery, task_id: str) -> ExecutionOutcome:
    digest = hashlib.sha256(f"{plan.plan_id}:{plan.template.goal}:{delivery.trigger_key}".encode("utf-8")).hexdigest()[:16]
    return ExecutionOutcome(
        status="completed",
        summary=f"已执行模板「{plan.template.name}」：{plan.template.goal}",
        artifact_id=f"art-{digest[:12]}",
        content_hash=digest,
    )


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
        max_transient_retries: int = 1,
    ) -> None:
        self.automation_store = automation_store
        self.task_store = task_store
        self.permission_checker = permission_checker or _default_permission_checker
        self.artifact_access_checker = artifact_access_checker or _default_artifact_access_checker
        self.runner_callback = runner_callback or _default_runner_callback
        self.max_transient_retries = max(0, int(max_transient_retries))

    def scan_and_execute_due(self, *, now_utc: datetime | None = None) -> list[dict[str, Any]]:
        """扫描到期计划并执行，返回本次已处理列表。"""
        claimed = self.automation_store.claim_due_triggers(now_utc=now_utc)
        results: list[dict[str, Any]] = []
        for plan, delivery in claimed:
            results.append(self.execute_delivery(plan, delivery, now_utc=now_utc))
        return results

    def trigger_manual(
        self,
        plan_id: str,
        *,
        user_id: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """手动执行：独立记账，不推迟下次定时计划（C2）。"""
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
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        prev_artifact_id = plan.last_artifact_id
        prev_fingerprint = plan.last_result_fingerprint

        # 1) 执行前实时复检权限（不复制创建时的临时授权，C3）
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

        # 2) 对接阶段 2 任务存储（同一 plan_id + trigger_key 幂等去重）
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
        claimed_pair = self.task_store.claim_task(task_rec.task_id, user_id=plan.user_id, worker_id="automation-worker")
        lease_token = claimed_pair[1] if claimed_pair else task_rec.lease_token

        # 3) 若模板要求人工确认，则直接挂起至 waiting_confirmation（C3）
        if plan.template.requires_confirmation:
            ticket = self.task_store.issue_confirmation(
                task_rec.task_id,
                user_id=plan.user_id,
                lease_token=lease_token,
                step_id="run_template",
                target=plan.template.template_id,
                args_summary={"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key},
                auth_scope="automation:execute",
                summary=f"确认执行自动化计划「{plan.name}」",
            )
            msg = f"等待确认后继续执行（确认编号：{ticket.confirmation_id}）"
            self.automation_store.update_delivery_result(
                plan.plan_id,
                delivery.delivery_id,
                status="waiting_confirmation",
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

        # 4) 执行模板并配合 S1 策略做短暂超时有限重试（C3）
        policy = S1ExecutionPolicy(max_tool_calls=max(2, self.max_transient_retries + 2), max_transient_retries=self.max_transient_retries)
        attempts = 0
        outcome = ExecutionOutcome(status="failed", error_message="未执行")
        while True:
            decision = policy.decide(
                tool_name=f"template:{plan.template.template_id}",
                arguments={"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key},
                operation_type="read",
            )
            if decision.action not in {"execute", DECISION_RETRY_READ}:
                break
            attempts += 1
            outcome = self.runner_callback(plan, delivery, task_rec.task_id)
            if outcome.status == "timeout":
                policy.record_outcome(
                    tool_name=f"template:{plan.template.template_id}",
                    arguments={"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key},
                    operation_type="read",
                    status="timeout",
                    result_summary=outcome.error_message or "timeout",
                )
                continue
            policy.record_outcome(
                tool_name=f"template:{plan.template.template_id}",
                arguments={"plan_id": plan.plan_id, "trigger_key": delivery.trigger_key},
                operation_type="read",
                status="success" if outcome.status == "completed" else "error",
                result_summary=outcome.summary or outcome.error_message or "",
            )
            break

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

        if outcome.status != "completed":
            err = outcome.error_message or "执行失败或工具超时"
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
                status="failed",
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
                status="failed",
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
                "status": "failed",
                "attempts": attempts,
                "error_message": err,
                "notification_id": notif.notification_id,
            }

        # 5) 执行成功：比对历史指纹、决定是否静默并写入站内通知（C4）
        fp = outcome.content_hash or hashlib.sha256(
            f"{outcome.summary}:{outcome.artifact_id or ''}".encode("utf-8")
        ).hexdigest()[:16]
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
        """从通知中心打开本次或上次交付产物：严格复检实时访问权限，撤权后禁止打开（C4）。"""
        notif = self.automation_store.get_notification(notification_id, user_id=user_id)
        artifact_id = notif.current_artifact_id if which == "current" else notif.previous_artifact_id
        if not artifact_id:
            raise ValueError("该通知没有关联的产物文件。")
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
            created_at=now_utc.isoformat(),
        )
        return self.automation_store.add_notification(notif)
