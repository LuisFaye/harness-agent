"""Phase E · 智能体角色模板管理 REST 路由（/agent-profiles）。

权限与安全边界：
- 普通已登录用户（GET /agent-profiles）：仅查看当前已启用角色的脱敏摘要；
- 管理员（owner / admin）：可查看全部角色（含历史版本）、创建/复制、编辑（强制 expected_revision 乐观锁 409）、
  回滚历史版本、安全试运行（只读受控测试，无外部写权限）。
"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from daily_agent.auth_dependencies import require_user
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.services.agent_profiles import (
    AgentProfileConflictError,
    AgentProfileError,
    AgentProfileNotFoundError,
    AgentProfileStore,
)
from daily_agent.services.runtime_capabilities import CollaborationFeatureFlags


class AgentProfileCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    role: str = Field(default="document", max_length=32)
    description: str = Field(default="", max_length=400)
    model_ref: str = Field(default="default", max_length=80)
    allowed_tools: list[str] | None = None
    allowed_skills: list[str] | None = None
    limits: dict[str, Any] | None = None
    output_contract: str = Field(default="member_findings_v1", max_length=64)
    enabled: bool = True
    delegatable: bool = True
    profile_id: str | None = Field(default=None, max_length=64)
    clone_from: str | None = Field(default=None, max_length=64)


class AgentProfileUpdateRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    name: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=400)
    model_ref: str | None = Field(default=None, max_length=80)
    allowed_tools: list[str] | None = None
    allowed_skills: list[str] | None = None
    limits: dict[str, Any] | None = None
    enabled: bool | None = None
    delegatable: bool | None = None
    change_note: str = Field(default="", max_length=200)


class AgentProfileRollbackRequest(BaseModel):
    target_revision: int = Field(ge=1)


class AgentProfileTrialRequest(BaseModel):
    sample_goal: str = Field(default="核对授权资料并输出结构化发现", min_length=1, max_length=500)
    requested_tools: list[str] = Field(default_factory=list)


def _is_admin(user: AuthenticatedUser) -> bool:
    if bool(getattr(user, "is_owner", False)):
        return True
    return str(getattr(user, "role", "") or "").lower() in {"owner", "admin"}


def register_agent_profile_routes(
    app: FastAPI,
    *,
    profile_store: AgentProfileStore | None = None,
    collaboration_flags: CollaborationFeatureFlags | None = None,
    require_user_dep: Callable[..., Any] = require_user,
) -> None:
    store = profile_store or AgentProfileStore()

    def _flags() -> CollaborationFeatureFlags:
        return collaboration_flags or CollaborationFeatureFlags.from_runtime_config()

    def _require_admin(user: AuthenticatedUser) -> None:
        if not _is_admin(user):
            raise HTTPException(
                status_code=403,
                detail={"code": "admin_required", "message": "仅管理员可修改或发布智能体角色配置。"},
            )
        if not _flags().agent_profiles:
            raise HTTPException(
                status_code=503,
                detail={"code": "agent_profiles_disabled", "message": "智能体配置管理入口已关闭，内置角色仍保持只读可用。"},
            )

    @app.get("/agent-profiles", tags=["agent-profiles"], summary="查询可用智能体角色配置（按身份过滤）")
    def list_agent_profiles(user: AuthenticatedUser = Depends(require_user_dep)) -> dict[str, Any]:
        is_admin = _is_admin(user)
        profiles = store.list_profiles(include_disabled=is_admin)
        return {
            "items": [p.to_public_summary(is_admin=is_admin) for p in profiles],
            "total": len(profiles),
            "can_manage": bool(is_admin and _flags().agent_profiles),
            "audit": store.list_audit_entries(limit=20) if is_admin else [],
        }

    @app.post("/agent-profiles", tags=["agent-profiles"], summary="创建或复制智能体角色配置（管理员）")
    def create_agent_profile(
        payload: AgentProfileCreateRequest,
        user: AuthenticatedUser = Depends(require_user_dep),
    ) -> dict[str, Any]:
        _require_admin(user)
        try:
            prof = store.create_profile(
                actor=user.id,
                name=payload.name,
                role=payload.role,
                description=payload.description,
                model_ref=payload.model_ref,
                allowed_tools=payload.allowed_tools,
                allowed_skills=payload.allowed_skills,
                limits=payload.limits,
                output_contract=payload.output_contract,
                enabled=payload.enabled,
                delegatable=payload.delegatable,
                profile_id=payload.profile_id,
                clone_from=payload.clone_from,
            )
        except AgentProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "profile_not_found", "message": str(exc)}) from exc
        except AgentProfileConflictError as exc:
            raise HTTPException(status_code=409, detail={"code": "profile_conflict", "message": str(exc)}) from exc
        except AgentProfileError as exc:
            raise HTTPException(status_code=422, detail={"code": "profile_invalid", "message": str(exc)}) from exc
        return {"profile": prof.to_public_summary(is_admin=True)}

    @app.patch("/agent-profiles/{profile_id}", tags=["agent-profiles"], summary="修改智能体角色配置（需匹配 revision）")
    def update_agent_profile(
        profile_id: str,
        payload: AgentProfileUpdateRequest,
        user: AuthenticatedUser = Depends(require_user_dep),
    ) -> dict[str, Any]:
        _require_admin(user)
        try:
            prof = store.update_profile(
                profile_id,
                actor=user.id,
                expected_revision=payload.expected_revision,
                name=payload.name,
                description=payload.description,
                model_ref=payload.model_ref,
                allowed_tools=payload.allowed_tools,
                allowed_skills=payload.allowed_skills,
                limits=payload.limits,
                enabled=payload.enabled,
                delegatable=payload.delegatable,
                change_note=payload.change_note,
            )
        except AgentProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "profile_not_found", "message": str(exc)}) from exc
        except AgentProfileConflictError as exc:
            raise HTTPException(status_code=409, detail={"code": "profile_conflict", "message": str(exc)}) from exc
        except AgentProfileError as exc:
            raise HTTPException(status_code=422, detail={"code": "profile_invalid", "message": str(exc)}) from exc
        return {"profile": prof.to_public_summary(is_admin=True)}

    @app.post("/agent-profiles/{profile_id}/rollback", tags=["agent-profiles"], summary="回滚角色配置至指定历史版本")
    def rollback_agent_profile(
        profile_id: str,
        payload: AgentProfileRollbackRequest,
        user: AuthenticatedUser = Depends(require_user_dep),
    ) -> dict[str, Any]:
        _require_admin(user)
        try:
            prof = store.rollback_profile(
                profile_id,
                target_revision=payload.target_revision,
                actor=user.id,
            )
        except AgentProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "profile_not_found", "message": str(exc)}) from exc
        except AgentProfileError as exc:
            raise HTTPException(status_code=422, detail={"code": "profile_invalid", "message": str(exc)}) from exc
        return {"profile": prof.to_public_summary(is_admin=True)}

    @app.post("/agent-profiles/{profile_id}/trial", tags=["agent-profiles"], summary="受控试运行角色工具与边界检查（无外部写权限）")
    def trial_agent_profile(
        profile_id: str,
        payload: AgentProfileTrialRequest,
        user: AuthenticatedUser = Depends(require_user_dep),
    ) -> dict[str, Any]:
        _require_admin(user)
        try:
            prof = store.get_profile(profile_id)
        except AgentProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "profile_not_found", "message": str(exc)}) from exc
        if not prof.enabled:
            return {
                "profile_id": prof.profile_id,
                "revision": prof.revision,
                "status": "blocked",
                "reason": "该角色当前处于停用状态，不会在协作任务中被委派。",
                "effective_tools": [],
                "denied_tools": list(payload.requested_tools),
                "write_access": False,
            }
        allowed_set = set(prof.allowed_tools)
        requested = list(payload.requested_tools) if payload.requested_tools else list(prof.allowed_tools)
        effective = [t for t in requested if t in allowed_set]
        denied = [t for t in requested if t not in allowed_set]
        return {
            "profile_id": prof.profile_id,
            "revision": prof.revision,
            "name": prof.name,
            "role": prof.role,
            "model_ref": prof.model_ref,
            "status": "ready",
            "sample_goal": payload.sample_goal,
            "effective_tools": effective,
            "denied_tools": denied,
            "limits": prof.limits.to_dict(),
            "output_contract": prof.output_contract,
            "write_access": False,
            "summary": (
                f"试运行边界校验通过：可见工具 {len(effective)} 个"
                + (f"，已拦截越权工具 {len(denied)} 个（{', '.join(denied)}）" if denied else "")
                + "；外部写权限关闭。"
            ),
        }
