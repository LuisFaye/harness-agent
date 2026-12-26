"""阶段 2.4 任务计划、指令、确认与步骤重试 HTTP 接口（/tasks）。

所有接口强制通过 Depends(require_user) 绑定当前登录身份，
明确区分 404（不存在/无权）、409（幂等请求冲突或重规划超限）与 400（参数错误）。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from daily_agent.auth_dependencies import require_user
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.task_models import TaskBudget, TaskStep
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


def register_task_routes(
    app: FastAPI,
    *,
    task_store: TaskStore | None = None,
) -> None:
    store = task_store or TaskStore()

    @app.get("/tasks", summary="查询当前用户的复杂任务列表")
    def list_tasks(
        session_id: str | None = Query(default=None, description="按会话过滤"),
        status: str | None = Query(default=None, description="按任务状态过滤"),
        limit: int = Query(default=20, ge=1, le=100),
        user: AuthenticatedUser = Depends(require_user),
    ):
        items = store.list_tasks(user_id=user.id, session_id=session_id, status=status, limit=limit)
        return {"items": [item.to_dict() for item in items], "total": len(items)}

    @app.post(
        "/tasks",
        summary="创建任务（支持 client_request_id 幂等去重）",
        responses={409: {"description": "相同 client_request_id 但任务正文不同"}},
    )
    def create_task(
        payload: TaskCreateRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
        steps = [
            TaskStep(
                step_id=s.step_id,
                title=s.title,
                depends_on=list(s.depends_on),
                acceptance_criteria=list(s.acceptance_criteria),
            )
            for s in payload.steps
        ]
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
            )
        except TaskConflictError as exc:
            raise HTTPException(status_code=409, detail={"code": "task_conflict", "message": str(exc)}) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=400, detail={"code": "task_invalid", "message": str(exc)}) from exc
        return {"task": task.to_dict(), "created": created}

    @app.get("/tasks/{task_id}", summary="获取任务计划、步骤验收、回执与排队指令详情")
    def get_task(
        task_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            task = store.get_task(task_id, user_id=user.id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        return {"task": task.to_dict()}

    @app.post(
        "/tasks/{task_id}/instructions",
        summary="向任务提交立即补充（amend）、排队问题（queue）或停止调整指令",
    )
    def submit_task_instruction(
        task_id: str,
        payload: TaskInstructionRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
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
        return {"task": task.to_dict(), "instruction": inst.to_dict()}

    @app.delete("/tasks/{task_id}/instructions/{instruction_id}", summary="取消一条排队中的后续指令")
    def cancel_task_instruction(
        task_id: str,
        instruction_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            task = store.cancel_queued_instruction(task_id, user_id=user.id, instruction_id=instruction_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=404, detail={"code": "instruction_not_found", "message": str(exc)}) from exc
        return {"task": task.to_dict()}

    @app.post("/tasks/{task_id}/steps/{step_id}/retry", summary="保留前置有效步骤并重试指定失败步骤")
    def retry_task_step(
        task_id: str,
        step_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            task = store.prepare_step_retry(task_id, user_id=user.id, step_id=step_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=400, detail={"code": "step_not_found", "message": str(exc)}) from exc
        return {"task": task.to_dict()}

    @app.post("/tasks/{task_id}/confirmations/{confirmation_id}", summary="单次消费待确认操作票据")
    def decide_confirmation(
        task_id: str,
        confirmation_id: str,
        payload: TaskConfirmationDecisionRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            ticket, consumed = store.consume_confirmation(
                task_id,
                user_id=user.id,
                confirmation_id=confirmation_id,
                approved=payload.approved,
                expected_target=payload.expected_target,
                expected_args_summary=payload.expected_args_summary,
                expected_auth_scope=payload.expected_auth_scope,
            )
            task = store.get_task(task_id, user_id=user.id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except TaskStoreError as exc:
            raise HTTPException(status_code=400, detail={"code": "confirmation_invalid", "message": str(exc)}) from exc
        return {"ticket": ticket.to_dict(), "consumed": consumed, "task": task.to_dict()}

    @app.post("/tasks/{task_id}/cancel", summary="请求取消任务（不覆盖已完成终态）")
    def cancel_task(
        task_id: str,
        payload: TaskCancelRequest | None = None,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            task = store.cancel_task(
                task_id,
                user_id=user.id,
                reason=(payload.reason if payload else "用户取消任务"),
            )
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": str(exc)}) from exc
        except StaleWorkerError as exc:
            raise HTTPException(status_code=409, detail={"code": "stale_worker", "message": str(exc)}) from exc
        return {"task": task.to_dict()}
