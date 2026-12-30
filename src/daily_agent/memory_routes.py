"""用户记忆管理 HTTP 路由（阶段 1.1 · S5）。

所有接口通过 Depends(require_user) 强制绑定当前登录用户，
支持按范围筛选、查看来源、新建、编辑、暂停/恢复与删除。
"""

from __future__ import annotations

from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from daily_agent.auth_dependencies import require_user
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.services.memory_management_service import MemoryManagementService


class MemoryCreateRequest(BaseModel):
    kind: Literal["preference", "fact", "constraint"] = Field(default="fact")
    scope: Literal["user", "timed", "session", "task"] = Field(default="user")
    key: str | None = Field(default=None, max_length=128)
    value: str = Field(default="", max_length=1000)
    memory_text: str = Field(default="", max_length=1000)
    session_id: str | None = Field(default=None, max_length=128)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    source_message: str = Field(default="", max_length=300)


class MemoryUpdateRequest(BaseModel):
    value: str | None = Field(default=None, max_length=1000)
    memory_text: str | None = Field(default=None, max_length=1000)
    scope: Literal["user", "timed", "session", "task"] | None = Field(default=None)
    expires_in_days: int | None = Field(default=None, ge=0, le=3650)


def register_memory_routes(
    app: FastAPI,
    *,
    memory_management_service: MemoryManagementService | None = None,
) -> None:
    service = memory_management_service or MemoryManagementService()

    @app.get("/memories", summary="查询当前用户的记忆列表（支持按作用域筛选）")
    def list_memories(
        scope: str | None = Query(default=None, description="按范围筛选：user / timed / session / task"),
        q: str | None = Query(default=None, description="按关键词搜索"),
        include_paused: bool = Query(default=True),
        include_expired: bool = Query(default=False),
        user: AuthenticatedUser = Depends(require_user),
    ):
        return service.list_memories(
            user_id=user.id,
            scope=scope or None,
            query=q,
            include_paused=include_paused,
            include_expired=include_expired,
        )

    @app.post("/memories", summary="新增一条用户记忆或限时偏好覆盖")
    def create_memory(
        payload: MemoryCreateRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
        item = service.create_memory(
            user_id=user.id,
            kind=payload.kind,
            scope=payload.scope,
            key=payload.key,
            value=payload.value,
            memory_text=payload.memory_text,
            session_id=payload.session_id,
            expires_in_days=payload.expires_in_days,
            source_message=payload.source_message,
        )
        return {"item": item}

    @app.patch("/memories/{memory_id}", summary="编辑一条用户记忆")
    def update_memory(
        memory_id: str,
        payload: MemoryUpdateRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
        item = service.update_memory(
            user_id=user.id,
            memory_id=memory_id,
            value=payload.value,
            memory_text=payload.memory_text,
            scope=payload.scope,
            expires_in_days=payload.expires_in_days,
        )
        if item is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "memory_not_found", "message": "未找到该记忆记录。"},
            )
        return {"item": item}

    @app.post("/memories/{memory_id}/pause", summary="暂停一条记忆，停止注入后续对话")
    def pause_memory(
        memory_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        item = service.set_paused(user_id=user.id, memory_id=memory_id, paused=True)
        if item is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "memory_not_found", "message": "未找到该记忆记录。"},
            )
        return {"item": item}

    @app.post("/memories/{memory_id}/resume", summary="恢复一条已暂停的记忆")
    def resume_memory(
        memory_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        item = service.set_paused(user_id=user.id, memory_id=memory_id, paused=False)
        if item is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "memory_not_found", "message": "未找到该记忆记录。"},
            )
        return {"item": item}

    @app.delete("/memories/{memory_id}", summary="删除一条记忆（不影响历史聊天原文）")
    def delete_memory(
        memory_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        deleted = service.delete_memory(user_id=user.id, memory_id=memory_id)
        if not deleted:
            raise HTTPException(
                status_code=404,
                detail={"code": "memory_not_found", "message": "未找到该记忆记录。"},
            )
        return {"status": "success", "memory_id": memory_id, "deleted": True}
