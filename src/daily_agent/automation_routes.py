"""阶段 3 通用自动化与通知中心 REST 路由（/automations）。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from daily_agent.auth_dependencies import require_user
from daily_agent.automation_executor import AutomationExecutor, AutomationUnavailableError
from daily_agent.automation_models import (
    AutomationTemplate,
    NOTIFY_ALWAYS,
    PLAN_STATUS_DISABLED,
    PLAN_STATUS_ENABLED,
    PLAN_STATUS_PAUSED,
    ScheduleRule,
)
from daily_agent.automation_store import AutomationNotFoundError, AutomationStore, AutomationStoreError
from daily_agent.automation_time import parse_natural_language_schedule, preview_next_triggers
from daily_agent.task_store import TaskStore


class PreviewScheduleRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=600, description="自然语言定时或事件需求")
    timezone: str = Field("Asia/Shanghai", description="IANA 时区名称")


class CreateAutomationRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    goal: str = Field(..., min_length=1, max_length=2000)
    template_id: str = Field("universal", max_length=64)
    input_sources: list[str] = Field(default_factory=list, description="按 A、B 顺序传两个当前用户的 xlsx 附件编号。月报执行必填，事件仅触发执行，不会替换输入。")
    acceptance_criteria: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)
    required_permissions: list[str] = Field(default_factory=list)
    requires_confirmation: bool = False
    operation_type: str = Field("read", description="read 或 write")
    expects_artifact: bool = False
    rule: dict[str, Any] = Field(default_factory=dict)
    project_id: str | None = None
    enabled: bool = False
    notify_policy: str = Field(NOTIFY_ALWAYS, description="always 或 change_only")


class EventTriggerRequest(BaseModel):
    event_type: str = Field("file_uploaded", description="file_uploaded 或 webhook")
    event_id: str = Field(..., min_length=1, max_length=128)


def register_automation_routes(
    app: FastAPI,
    *,
    require_user_dep: Callable[..., Any] = require_user,
    automation_store_factory: Callable[[], AutomationStore] | None = None,
    executor_factory: Callable[[], AutomationExecutor] | None = None,
    task_store_factory: Callable[[], TaskStore] | None = None,
) -> None:
    def _store() -> AutomationStore:
        return automation_store_factory() if automation_store_factory else AutomationStore()

    def _executor() -> AutomationExecutor:
        if executor_factory:
            return executor_factory()
        t_store = task_store_factory() if task_store_factory else TaskStore()
        return AutomationExecutor(automation_store=_store(), task_store=t_store, runner_callback=None)

    def _is_admin(user: Any) -> bool:
        if bool(getattr(user, "is_owner", False)):
            return True
        role = str(getattr(user, "role", "") or "").lower()
        return role in {"owner", "admin"}

    @app.post("/automations/preview", tags=["automations"], summary="自然语言定时预览与最近三次触发时间")
    def preview_automation(
        req: PreviewScheduleRequest,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        del user
        try:
            return parse_natural_language_schedule(req.prompt, timezone_name=req.timezone)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"时区或规则解析失败：{exc}") from exc

    @app.get("/automations", tags=["automations"], summary="查询当前用户的通用自动化计划列表")
    def list_automations(
        status: str | None = None,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        plans = _store().list_plans(user_id=user.id, status=status)
        now = datetime.now(timezone.utc)
        items = []
        for p in plans:
            data = p.to_dict()
            data["next_runs_preview"] = preview_next_triggers(p.rule, now_utc=now, count=3) if p.status == PLAN_STATUS_ENABLED else []
            items.append(data)
        return {"items": items, "total": len(items)}

    @app.post("/automations", tags=["automations"], summary="创建通用自动化计划（默认停用或确认后启用）")
    def create_automation(
        req: CreateAutomationRequest,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        try:
            rule = ScheduleRule.from_dict(req.rule)
            template = AutomationTemplate(
                template_id=req.template_id,
                name=req.name,
                goal=req.goal,
                input_sources=list(req.input_sources),
                acceptance_criteria=list(req.acceptance_criteria),
                allowed_tools=list(req.allowed_tools),
                required_permissions=list(req.required_permissions),
                requires_confirmation=req.requires_confirmation,
                operation_type="write" if req.input_sources else req.operation_type,
                expects_artifact=req.expects_artifact,
            )
            plan = _store().create_plan(
                user_id=user.id,
                name=req.name,
                template=template,
                rule=rule,
                project_id=req.project_id,
                status=PLAN_STATUS_ENABLED if req.enabled else PLAN_STATUS_DISABLED,
                notify_policy=req.notify_policy,
            )
            return plan.to_dict()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/automations/{plan_id}/pause", tags=["automations"], summary="暂停自动化计划")
    def pause_automation(plan_id: str, user=Depends(require_user_dep)) -> dict[str, Any]:
        try:
            return _store().set_plan_status(plan_id, user_id=user.id, status=PLAN_STATUS_PAUSED).to_dict()
        except AutomationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/automations/{plan_id}/resume", tags=["automations"], summary="启用/恢复自动化计划")
    def resume_automation(plan_id: str, user=Depends(require_user_dep)) -> dict[str, Any]:
        try:
            return _store().set_plan_status(plan_id, user_id=user.id, status=PLAN_STATUS_ENABLED).to_dict()
        except AutomationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/automations/{plan_id}/run-now", tags=["automations"], summary="立即手动执行一次（不影响下次计划时间）")
    def run_automation_now(plan_id: str, user=Depends(require_user_dep)) -> dict[str, Any]:
        try:
            return _executor().trigger_manual(plan_id, user_id=user.id)
        except AutomationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AutomationUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc

    @app.post("/automations/events", tags=["automations"], summary="接收去重事件触发（如文件上传完成）")
    def trigger_automation_event(req: EventTriggerRequest, user=Depends(require_user_dep)) -> dict[str, Any]:
        try:
            results = _executor().handle_event(user_id=user.id, event_type=req.event_type, event_id=req.event_id)
            return {"triggered": len(results), "results": results}
        except AutomationUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc

    @app.get("/automations/notifications", tags=["automations"], summary="获取站内通知中心列表")
    def list_automation_notifications(
        unread_only: bool = False,
        limit: int = 50,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        items = _store().list_notifications(user_id=user.id, unread_only=unread_only, limit=limit)
        return {"items": [i.to_dict() for i in items], "total": len(items)}

    @app.post("/automations/notifications/{notification_id}/read", tags=["automations"], summary="标记通知已读")
    def mark_automation_notification_read(notification_id: str, user=Depends(require_user_dep)) -> dict[str, Any]:
        try:
            return _store().mark_notification_read(notification_id, user_id=user.id).to_dict()
        except AutomationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/automations/notifications/{notification_id}/artifact", tags=["automations"], summary="复检权限后访问通知关联产物")
    def open_automation_notification_artifact(
        notification_id: str,
        which: str = "current",
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        try:
            return _executor().open_notification_artifact(notification_id, user_id=user.id, which=which)
        except AutomationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, AutomationStoreError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/automations/health", tags=["automations"], summary="自动化调度运行状态与积压排障快照（按身份过滤）")
    def get_automation_health(user=Depends(require_user_dep)) -> dict[str, Any]:
        is_admin = _is_admin(user)
        exec_ready = False
        try:
            exec_ready = _executor().is_ready
        except Exception:
            exec_ready = False
        return _store().get_health_snapshot(
            user_id=getattr(user, "id", None),
            is_admin=is_admin,
            executor_ready=exec_ready,
            scheduler_active=False,
        )
