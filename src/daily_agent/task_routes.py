"""阶段 2.4 任务计划、指令、确认与步骤重试 HTTP 接口（/tasks）。

所有接口强制通过 Depends(require_user) 绑定当前登录身份，
明确区分 404（不存在/无权）、409（幂等请求冲突或重规划超限）与 400（参数错误）。
"""

from __future__ import annotations

from typing import Any, Callable, Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from daily_agent.auth_dependencies import require_user
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.services.task_actions import TaskMemberRepository, sanitize_member_detail
from daily_agent.task_models import TASK_TERMINAL_STATUSES, TaskBudget, TaskStep
from daily_agent.task_store import (
    StaleWorkerError,
    TaskConflictError,
    TaskNotFoundError,
    TaskStore,
    TaskStoreError,
)


class TaskStepCreateInput(BaseModel):
    step_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    depends_on: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)


class TaskCreateRequest(BaseModel):
    session_id: str = Field(default="default", min_length=1, max_length=128)
    original_goal: str = Field(min_length=1, max_length=2000)
    active_requirements: list[str] | None = None
    project_id: str | None = Field(default=None, max_length=128)
    client_request_id: str | None = Field(default=None, max_length=128)
    parent_task_id: str | None = Field(default=None, max_length=64)
    steps: list[TaskStepCreateInput] = Field(default_factory=list)
    input_versions: dict[str, Any] = Field(default_factory=dict)
    max_tool_calls: int = Field(default=12, ge=1, le=100)
    max_replans: int = Field(default=2, ge=0, le=10)


class TaskInstructionRequest(BaseModel):
    client_request_id: str = Field(min_length=1, max_length=128)
    kind: Literal["amend", "queue", "stop_and_adjust", "regenerate"] = Field(default="amend")
    content: str = Field(min_length=1, max_length=2000)
    invalidated_step_ids: list[str] = Field(default_factory=list)


class TaskConfirmationDecisionRequest(BaseModel):
    approved: bool
    expected_target: str | None = None
    expected_args_summary: dict[str, Any] | None = None
    expected_auth_scope: str | None = None


class TaskCancelRequest(BaseModel):
    reason: str = Field(default="用户取消任务", max_length=240)


class TaskMemberCancelRequest(BaseModel):
    reason: str = Field(default="用户取消该成员分支", max_length=240)
    impact_acknowledged: bool = Field(default=True, description="是否确认下游依赖步骤将进入等待处理")


class TaskExecuteRequest(BaseModel):
    attachment_ids: list[str] | None = Field(default=None, description="可选，更换已授权会话附件编号；省略或空数组沿用原绑定。")
    output_columns: list[str] | None = Field(default=None, description="可选，月报输出列顺序，缺少校验所需列时无法交付。")


def register_task_routes(
    app: FastAPI,
    *,
    task_store: TaskStore | None = None,
    project_access_checker: Callable[[str, str], bool] | None = None,
    task_dispatcher: Any | None = None,
    automation_executor: Any | None = None,
) -> None:
    store = task_store or TaskStore()
    member_repo = TaskMemberRepository(store)

    def authorized(task_id: str, uid: str):
        try:
            task = store.get_task(task_id, user_id=uid)
        except TaskNotFoundError as exc:
            raise HTTPException(404, detail="未找到任务") from exc
        if task.project_id and (not project_access_checker or not project_access_checker(uid, task.project_id)):
            raise HTTPException(403, detail="项目访问权限已撤销。")
        return task

    @app.get("/tasks", summary="查询当前用户的复杂任务列表")
    def list_tasks(
        session_id: str | None = Query(default=None, description="按会话过滤"),
        status: str | None = Query(default=None, description="按任务状态过滤"),
        limit: int = Query(default=20, ge=1, le=100),
        user: AuthenticatedUser = Depends(require_user),
    ):
        items = store.list_tasks(user_id=user.id, session_id=session_id, status=status, limit=limit)
        items = [t for t in items if not t.project_id or (project_access_checker and project_access_checker(user.id, t.project_id))]
        return {"items": [store.public_task(item) for item in items], "total": len(items)}

    @app.post(
        "/tasks",
        summary="创建任务（支持 client_request_id 幂等去重）",
        responses={409: {"description": "相同 client_request_id 但任务正文不同"}},
    )
    def create_task(
        payload: TaskCreateRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
        if payload.project_id and project_access_checker is not None:
            if not project_access_checker(user.id, payload.project_id):
                raise HTTPException(
                    status_code=403,
                    detail={"code": "project_forbidden", "message": "当前用户无权访问指定项目，已拒绝创建任务。"},
                )
        steps = [
            TaskStep(
                step_id=s.step_id,
                title=s.title,
                depends_on=list(s.depends_on),
                acceptance_criteria=list(s.acceptance_criteria),
            )
            for s in payload.steps
        ]
        if not steps and task_dispatcher is not None:
            from daily_agent.services.task_dispatch_service import is_supported_monthly_report_query, build_monthly_report_steps
            if is_supported_monthly_report_query(payload.original_goal):
                steps = build_monthly_report_steps()
        try:
            task, created = store.create_or_dedupe_task(
                user_id=user.id,
                session_id=payload.session_id,
                original_goal=payload.original_goal,
                active_requirements=payload.active_requirements,
                steps=steps,
                budget=TaskBudget(
                    max_tool_calls=payload.max_tool_calls,
                    max_replans=payload.max_replans,
                ),
                client_request_id=payload.client_request_id,
                project_id=payload.project_id,
                parent_task_id=payload.parent_task_id,
                extra_fingerprint=(payload.input_versions or None),
            )
        except TaskConflictError as exc:
            raise HTTPException(status_code=409, detail={"code": "task_conflict", "message": str(exc)}) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=400, detail={"code": "task_invalid", "message": str(exc)}) from exc
        return {"task": store.public_task(task), "created": created}

    @app.get("/tasks/{task_id}", summary="获取任务计划、步骤验收、回执与排队指令详情")
    def get_task(
        task_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            task = authorized(task_id, user.id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        return {"task": store.public_task(task)}

    @app.get("/tasks/{task_id}/members/{member_run_id}", summary="展开指定子智能体成员尝试的工具摘要、用量与原文依据")
    def get_task_member_detail(
        task_id: str,
        member_run_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        task = authorized(task_id, user.id)
        try:
            _, member = member_repo.get_member_attempt(task.task_id, user_id=user.id, member_run_id=member_run_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "member_run_not_found", "message": str(exc)}) from exc
        return {"member": sanitize_member_detail(task, member)}

    @app.post("/tasks/{task_id}/members/{member_run_id}/cancel", summary="取消单个在途成员分支并阻断迟到写回")
    def cancel_task_member(
        task_id: str,
        member_run_id: str,
        payload: TaskMemberCancelRequest | None = None,
        user: AuthenticatedUser = Depends(require_user),
    ):
        authorized(task_id, user.id)
        try:
            task, member, affected_downstream = member_repo.cancel_member_attempt(
                task_id,
                user_id=user.id,
                member_run_id=member_run_id,
                reason=(payload.reason if payload else "用户取消该成员分支"),
            )
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "member_run_not_found", "message": str(exc)}) from exc
        except TaskConflictError as exc:
            raise HTTPException(status_code=409, detail={"code": "member_cancel_conflict", "message": str(exc)}) from exc
        return {
            "member": sanitize_member_detail(task, member),
            "affected_downstream_steps": affected_downstream,
            "task": store.public_task(task),
        }

    @app.post(
        "/tasks/{task_id}/instructions",
        summary="向任务提交立即补充（amend）、排队问题（queue）或停止调整指令",
    )
    def submit_task_instruction(
        task_id: str,
        payload: TaskInstructionRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
        authorized(task_id, user.id)
        try:
            task, inst = store.submit_instruction(
                task_id,
                user_id=user.id,
                client_request_id=payload.client_request_id,
                kind=payload.kind,
                content=payload.content,
                invalidated_step_ids=payload.invalidated_step_ids or None,
            )
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except TaskConflictError as exc:
            raise HTTPException(status_code=409, detail={"code": "task_conflict", "message": str(exc)}) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=400, detail={"code": "task_invalid", "message": str(exc)}) from exc
        return {"task": store.public_task(task), "instruction": inst.to_dict()}

    @app.delete("/tasks/{task_id}/instructions/{instruction_id}", summary="取消一条排队中的后续指令")
    def cancel_task_instruction(
        task_id: str,
        instruction_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        authorized(task_id, user.id)
        try:
            task = store.cancel_queued_instruction(task_id, user_id=user.id, instruction_id=instruction_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except TaskConflictError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=404, detail={"code": "instruction_not_found", "message": str(exc)}) from exc
        return {"task": store.public_task(task)}

    @app.post("/tasks/{task_id}/steps/{step_id}/retry", summary="保留前置有效步骤并重试指定失败步骤")
    def retry_task_step(
        task_id: str,
        step_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        authorized(task_id, user.id)
        try:
            task = store.prepare_step_retry(task_id, user_id=user.id, step_id=step_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except TaskConflictError as exc:
            raise HTTPException(status_code=409, detail={"code": "task_conflict", "message": str(exc)}) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=400, detail={"code": "step_not_found", "message": str(exc)}) from exc
        return {"task": store.public_task(task)}

    @app.post("/tasks/{task_id}/confirmations/{confirmation_id}", summary="单次消费待确认操作票据")
    def decide_confirmation(
        task_id: str,
        confirmation_id: str,
        payload: TaskConfirmationDecisionRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            task = authorized(task_id, user.id)
            pending = next((t for t in task.confirmations if t.confirmation_id == confirmation_id), None)
            delivery = None
            if pending and pending.status == "pending" and pending.auth_scope == "automation:execute":
                if not automation_executor:
                    raise HTTPException(503, detail="自动化执行器未就绪。")
                try:
                    delivery = automation_executor.resolve_pending(task, pending)
                except PermissionError as exc:
                    raise HTTPException(403, detail=str(exc)) from exc
            ticket, consumed = store.consume_confirmation(
                task_id,
                user_id=user.id,
                confirmation_id=confirmation_id,
                approved=payload.approved,
                expected_target=delivery[0].template.template_id if delivery else payload.expected_target,
                expected_args_summary=automation_executor.confirmation_args(*delivery) if delivery else payload.expected_args_summary,
                expected_auth_scope="automation:execute" if delivery else payload.expected_auth_scope,
            )
            if delivery and ticket.status == "invalidated" and ticket.plan_version == task.plan_version:
                reason = "原确认已失效，请核对输入文件及计划后重新触发。"
                store.cancel_task(task_id, user_id=user.id, reason=reason)
                automation_executor.automation_store.update_delivery_result(
                    delivery[0].plan_id, delivery[1].delivery_id, task_id=task_id,
                    status="cancelled", summary=reason, notified=False,
                )
                raise HTTPException(409, detail=reason)
            if delivery and consumed:
                automation_executor.resume_delivery(*delivery, approved=payload.approved)
            task = authorized(task_id, user.id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=400, detail={"code": "confirmation_invalid", "message": str(exc)}) from exc
        if not consumed and (task.status in TASK_TERMINAL_STATUSES or task.cancel_requested):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "confirmation_expired",
                    "message": f"任务已处于终态（{task.status}），原确认票据已作废，未重新排队。",
                    "consumed": False,
                    "ticket": ticket.to_dict(),
                    "task": store.public_task(task),
                },
            )
        return {"ticket": ticket.to_dict(), "consumed": consumed, "task": store.public_task(task)}

    @app.post("/tasks/{task_id}/pause", summary="请求任务在下一个安全步骤暂停",
              description="返回最新任务。pause_requested 表示已受理，状态变为 paused 后才可修订或换版继续。"
                          "支持月报工作流与多智能体协作任务。无权访问返回 403，任务不存在返回 404，非运行中返回 409。")
    def pause_task(task_id: str, user: AuthenticatedUser = Depends(require_user)):
        task = authorized(task_id, user.id)
        pausable = (
            any(step.step_id == "align_depts" for step in task.steps)
            or str(task.execution_kind or "").startswith("team_")
            or len(task.steps) >= 2
        )
        if not pausable:
            raise HTTPException(409, detail="该任务不支持分步暂停。")
        try:
            return {"task": store.public_task(store.request_pause(task_id, user_id=user.id))}
        except TaskConflictError as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @app.post("/tasks/{task_id}/cancel", summary="请求取消任务（不覆盖已完成终态）")
    def cancel_task(
        task_id: str,
        payload: TaskCancelRequest | None = None,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            authorized(task_id, user.id)
            task = store.cancel_task(
                task_id,
                user_id=user.id,
                reason=(payload.reason if payload else "用户取消任务"),
            )
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except StaleWorkerError as exc:
            raise HTTPException(status_code=409, detail={"code": "stale_worker", "message": str(exc)}) from exc
        return {"task": store.public_task(task)}

    @app.post(
        "/tasks/{task_id}/execute", summary="按任务编号执行或恢复两期月报",
        description="不传附件或传空数组会使用已绑定的 A、B 期工作簿。更换文件需按 A、B 顺序传入两个已授权附件编号。"
                    "返回 status、task、response_text 和交付结果。缺少输入时返回 needs_input。"
                    "task.can_resume 表示检测到同机执行进程已退出，继续时仍会复核执行权。"
                    "项目撤权返回 403，任务不存在返回 404，输入与任务状态冲突或计划不支持返回 409。",
    )
    def execute_task(
        task_id: str,
        payload: TaskExecuteRequest | None = None,
        user: AuthenticatedUser = Depends(require_user),
    ):
        if task_dispatcher is None:
            raise HTTPException(
                status_code=503,
                detail={"code": "task_executor_unavailable", "message": "任务执行服务未就绪"},
            )
        try:
            authorized(task_id, user.id)
            outcome = task_dispatcher.execute_existing_task(
                task_id=task_id,
                user_id=user.id,
                attachment_ids=payload.attachment_ids if payload else None,
                output_columns=payload.output_columns if payload else None,
            )
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except TaskConflictError as exc:
            raise HTTPException(status_code=409, detail={"code": "task_conflict", "message": str(exc)}) from exc
        return {
            "status": outcome.status,
            "response_text": outcome.response_text,
            "execution_source": outcome.execution_source,
            "task": store.public_task(outcome.task) if outcome.task else None,
            "artifact_ids": outcome.artifact_ids or [],
            "queued_followups": outcome.queued_followups or [],
            "s1_metrics": outcome.workflow_result.s1_metrics if outcome.workflow_result else None,
            "s6_report": (
                outcome.workflow_result.s6_report
                if outcome.workflow_result
                else (outcome.team_result.s6_report if outcome.team_result else None)
            ),
            "usage_summary": outcome.team_result.usage_summary if outcome.team_result else None,
        }
