"""任务可执行动作计算与成员尝试明细辅助模块。

将成员尝试存储、单成员取消、证据摘要与服务端实时计算的 allowed_actions
从 task_store.py 中拆出，保持主存储文件精简清晰（符合第 5.1 节约束）。
"""

from __future__ import annotations

from typing import Any

from daily_agent.task_models import (
    STEP_STATUS_COMPLETED,
    STEP_STATUS_FAILED,
    STEP_STATUS_INVALIDATED,
    TASK_STATUS_CANCELLED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_NEEDS_VERIFICATION,
    TASK_STATUS_PAUSED,
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_WAITING_CONFIRMATION,
    TASK_STATUS_WAITING_INPUT,
    TASK_TERMINAL_STATUSES,
    TaskMemberAttempt,
    TaskRecord,
    utc_now_iso,
)
from daily_agent.task_store import (
    StaleWorkerError,
    TaskConflictError,
    TaskNotFoundError,
    TaskStore,
)


def compute_allowed_actions(
    task: TaskRecord,
    *,
    can_resume: bool = False,
    member_cancel_enabled: bool = True,
) -> list[str]:
    """按任务当前实时状态计算前端可执行动作，替代页面对月报步骤 ID 的硬编码。"""
    actions: list[str] = []
    status = task.status
    is_terminal = status in TASK_TERMINAL_STATUSES

    if not is_terminal and not task.cancel_requested:
        actions.append("cancel")
        if task.budget.used_replans < task.budget.max_replans:
            actions.append("amend")
        actions.append("queue")

    if status == TASK_STATUS_RUNNING and not can_resume and not task.pause_requested and not task.cancel_requested:
        actions.append("pause")

    if (can_resume or status in {TASK_STATUS_PAUSED, TASK_STATUS_QUEUED, TASK_STATUS_WAITING_INPUT}) and not task.cancel_requested:
        actions.append("resume")
        if not any(c.status == "confirmed" for c in task.confirmations):
            actions.append("replace_attachments")

    if status == TASK_STATUS_WAITING_CONFIRMATION and any(c.status == "pending" for c in task.confirmations):
        actions.append("decide_confirmation")

    if status in {TASK_STATUS_FAILED, TASK_STATUS_PAUSED, TASK_STATUS_QUEUED} and any(
        s.status == STEP_STATUS_FAILED for s in task.steps
    ):
        actions.append("retry_step")

    if (
        member_cancel_enabled
        and status == TASK_STATUS_RUNNING
        and any(m.state in {"assigned", "running"} and not m.cancel_requested for m in task.member_runs)
    ):
        actions.append("cancel_member")

    if task.member_runs:
        actions.append("inspect_member")

    return actions


def sanitize_member_detail(task: TaskRecord, member: TaskMemberAttempt) -> dict[str, Any]:
    """返回单个成员尝试的授权详情（供 GET /tasks/{id}/members/{member_run_id} 使用）。"""
    evidences = []
    for ref in member.evidence_refs:
        entry = task.evidence_catalog.get(ref)
        if entry:
            evidences.append(
                {
                    "evidence_id": ref,
                    "file_id": entry.get("file_id"),
                    "file_version": entry.get("file_version"),
                    "filename": entry.get("filename"),
                    "locator": entry.get("locator"),
                    "snippet": entry.get("snippet"),
                }
            )
    return {
        "task_id": task.task_id,
        "plan_version": task.plan_version,
        "member_run_id": member.member_run_id,
        "member_instance_id": member.member_instance_id,
        "step_id": member.step_id,
        "profile_id": member.profile_id,
        "profile_revision": member.profile_revision,
        "role": member.role,
        "display_name": member.display_name,
        "attempt_no": member.attempt_no,
        "parent_framework_run_id": member.parent_framework_run_id,
        "framework_task_id": member.framework_task_id,
        "scope_summary": member.scope_summary,
        "bound_file_ids": list(member.bound_file_ids),
        "state": member.state,
        "started_at": member.started_at,
        "finished_at": member.finished_at,
        "tool_calls": list(member.tool_calls),
        "findings": list(member.findings),
        "evidence_refs": list(member.evidence_refs),
        "evidences": evidences,
        "missing": list(member.missing),
        "usage": dict(member.usage) if isinstance(member.usage, dict) else None,
        "model_id": member.model_id,
        "error_message": member.error_message,
        "cancel_requested": member.cancel_requested,
        "can_cancel": member.state in {"assigned", "running"} and not member.cancel_requested and task.status == TASK_STATUS_RUNNING,
    }


class TaskMemberRepository:
    """在 TaskStore 锁内维护成员尝试、证据目录、执行元信息与单成员取消。"""

    def __init__(self, store: TaskStore) -> None:
        self.store = store

    def update_task_execution_meta(
        self,
        task_id: str,
        *,
        user_id: str,
        execution_kind: str | None = None,
        team_mode: str | None = None,
        route_reason: str | None = None,
        input_bindings: dict[str, Any] | None = None,
        profile_revisions: dict[str, int] | None = None,
        message_run_id: str | None = None,
        deliverable_ids: list[str] | None = None,
        steps_replace: list[Any] | None = None,
    ) -> TaskRecord:
        with self.store._locked():
            rec = self.store._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            if execution_kind is not None:
                rec.execution_kind = execution_kind
            if team_mode is not None:
                rec.team_mode = team_mode
            if route_reason is not None:
                rec.route_reason = route_reason
            if input_bindings is not None:
                rec.input_bindings = dict(input_bindings)
            if profile_revisions is not None:
                rec.profile_revisions = dict(profile_revisions)
            if message_run_id is not None:
                rec.message_run_id = message_run_id
            if deliverable_ids is not None:
                rec.deliverable_ids = list(dict.fromkeys([*rec.deliverable_ids, *deliverable_ids]))
            if steps_replace is not None:
                rec.steps = list(steps_replace)
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self.store._write_record(rec)
            return rec

    def upsert_member_attempt(
        self,
        task_id: str,
        *,
        user_id: str,
        lease_token: int,
        attempt: TaskMemberAttempt,
        new_evidences: dict[str, dict[str, Any]] | None = None,
        expected_plan_version: int | None = None,
    ) -> TaskRecord:
        """写入或更新成员尝试；校验执行租约、计划版本与单成员取消标记，拒绝过期写回。"""
        with self.store._locked():
            rec = self.store._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            if expected_plan_version is not None and rec.plan_version != expected_plan_version:
                raise StaleWorkerError(
                    f"计划版本已变更（成员={expected_plan_version}，当前={rec.plan_version}），拒绝旧成员写回。"
                )
            idx = next(
                (
                    i
                    for i, m in enumerate(rec.member_runs)
                    if m.member_run_id == attempt.member_run_id
                    or (
                        m.member_instance_id == attempt.member_instance_id
                        and m.attempt_no == attempt.attempt_no
                        and m.plan_version == attempt.plan_version
                    )
                ),
                None,
            )
            if idx is not None:
                existing = rec.member_runs[idx]
                if existing.cancel_requested or existing.state == "cancelled":
                    raise StaleWorkerError(f"成员运行 {attempt.member_run_id} 已取消，拒绝迟到结果写回。")
                rec.member_runs[idx] = attempt
            else:
                rec.member_runs.append(attempt)

            if new_evidences:
                for ev_id, ev_data in new_evidences.items():
                    rec.evidence_catalog[ev_id] = dict(ev_data)

            rec.version += 1
            rec.updated_at = utc_now_iso()
            self.store._write_record(rec)
            return rec

    def get_member_attempt(self, task_id: str, *, user_id: str, member_run_id: str) -> tuple[TaskRecord, TaskMemberAttempt]:
        rec = self.store.get_task(task_id, user_id=user_id)
        member = next((m for m in rec.member_runs if m.member_run_id == member_run_id), None)
        if member is None:
            raise TaskNotFoundError(f"未找到成员运行记录：{member_run_id}")
        return rec, member

    def cancel_member_attempt(
        self,
        task_id: str,
        *,
        user_id: str,
        member_run_id: str,
        reason: str = "用户取消该成员分支",
    ) -> tuple[TaskRecord, TaskMemberAttempt, list[str]]:
        """取消单个成员分支，阻止其后续写回，并标出受影响的下游步骤。"""
        with self.store._locked():
            rec = self.store._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            if rec.status in TASK_TERMINAL_STATUSES:
                raise TaskConflictError("任务已结束，无法单独取消成员。")
            member = next((m for m in rec.member_runs if m.member_run_id == member_run_id), None)
            if member is None:
                raise TaskNotFoundError(f"未找到成员运行记录：{member_run_id}")
            if member.state in {"completed", "failed", "cancelled"}:
                raise TaskConflictError(f"成员当前状态为 {member.state}，无法取消。")
            now = utc_now_iso()
            member.cancel_requested = True
            member.state = "cancelled"
            member.finished_at = now
            member.error_message = reason
            member.updated_at = now

            affected_downstream: list[str] = []
            for step in rec.steps:
                if step.step_id == member.step_id:
                    step.status = STEP_STATUS_FAILED
                    step.error_message = reason
                    step.updated_at = now
                elif member.step_id and member.step_id in step.depends_on:
                    affected_downstream.append(step.step_id)
                    if step.step_id not in step.blocked_by:
                        step.blocked_by.append(member.step_id)
                    if step.status == STEP_STATUS_COMPLETED:
                        step.status = STEP_STATUS_INVALIDATED
                    step.updated_at = now

            rec.version += 1
            rec.updated_at = now
            self.store._write_record(rec)
            return rec, member, affected_downstream
