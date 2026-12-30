"""阶段 4.1 项目空间与知识库 REST 接口（/projects）。"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from daily_agent.auth_dependencies import require_user
from daily_agent.project_space import (
    ProjectAccessDeniedError,
    ProjectNotFoundError,
    ProjectSpaceStore,
)


class CreateProjectRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field("", max_length=500)
    rules: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)
    repos: list[str] = Field(default_factory=list)
    member_user_ids: list[str] = Field(default_factory=list)


class UpsertDocumentRequest(BaseModel):
    doc_id: str | None = None
    title: str = Field(..., min_length=1, max_length=200)
    source: str = Field("upload", max_length=200)
    sections: list[dict[str, str]] = Field(default_factory=list)


class MigrateSessionRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=128)


class ConfirmExperienceRequest(BaseModel):
    approved: bool = True


def register_project_routes(
    app: FastAPI,
    *,
    require_user_dep: Callable[..., Any] = require_user,
    project_store_factory: Callable[[], ProjectSpaceStore] | None = None,
) -> None:
    def _store() -> ProjectSpaceStore:
        return project_store_factory() if project_store_factory else ProjectSpaceStore()

    @app.get("/projects", tags=["projects"], summary="列出当前用户有权限访问的项目空间")
    def list_projects(user=Depends(require_user_dep)) -> dict[str, Any]:
        items = _store().list_projects(user_id=user.id)
        return {"items": [p.to_dict() for p in items], "total": len(items)}

    @app.post("/projects", tags=["projects"], summary="创建项目空间")
    def create_project(req: CreateProjectRequest, user=Depends(require_user_dep)) -> dict[str, Any]:
        proj = _store().create_project(
            owner_user_id=user.id,
            name=req.name,
            description=req.description,
            rules=req.rules,
            allowed_tools=req.allowed_tools,
            repos=req.repos,
            member_user_ids=req.member_user_ids,
        )
        return proj.to_dict()

    @app.get("/projects/{project_id}", tags=["projects"], summary="获取项目详情（严格成员权限校验）")
    def get_project(project_id: str, user=Depends(require_user_dep)) -> dict[str, Any]:
        try:
            return _store().get_project(project_id, user_id=user.id).to_dict()
        except ProjectAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/projects/{project_id}/documents", tags=["projects"], summary="接入或增量更新项目版本化资料")
    def upsert_project_document(
        project_id: str,
        req: UpsertDocumentRequest,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        try:
            doc = _store().ingest_or_update_document(
                project_id,
                user_id=user.id,
                doc_id=req.doc_id,
                title=req.title,
                source=req.source,
                sections=req.sections,
            )
            return doc.to_dict()
        except ProjectAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/projects/{project_id}/documents/{doc_id}/revoke", tags=["projects"], summary="撤销资料访问权限（立即从检索移除）")
    def revoke_project_document(project_id: str, doc_id: str, user=Depends(require_user_dep)) -> dict[str, Any]:
        try:
            return _store().revoke_or_delete_document(project_id, doc_id, user_id=user.id, revoke=True).to_dict()
        except ProjectAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/projects/{project_id}/documents/{doc_id}", tags=["projects"], summary="删除资料（立即从检索移除）")
    def delete_project_document(project_id: str, doc_id: str, user=Depends(require_user_dep)) -> dict[str, Any]:
        try:
            return _store().revoke_or_delete_document(project_id, doc_id, user_id=user.id, delete=True).to_dict()
        except ProjectAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/projects/{project_id}/search", tags=["projects"], summary="项目资料关键词与页码定位检索")
    def search_project_knowledge(
        project_id: str,
        q: str,
        top_k: int = 5,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        try:
            hits = _store().search_knowledge(project_id, user_id=user.id, query=q, top_k=top_k)
            return {"project_id": project_id, "query": q, "items": hits, "total": len(hits)}
        except ProjectAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/projects/{project_id}/migrate-session/preview", tags=["projects"], summary="预览会话迁移至项目的权限与资料变化")
    def preview_migrate_session(
        project_id: str,
        req: MigrateSessionRequest,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        try:
            return _store().preview_session_migration(user_id=user.id, session_id=req.session_id, target_project_id=project_id)
        except ProjectAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/projects/{project_id}/migrate-session", tags=["projects"], summary="确认将会话迁移至目标项目")
    def migrate_session(
        project_id: str,
        req: MigrateSessionRequest,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        try:
            return _store().migrate_session(user_id=user.id, session_id=req.session_id, target_project_id=project_id).to_dict()
        except ProjectAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/projects/{project_id}/experience/{candidate_id}", tags=["projects"], summary="确认或拒绝项目经验记忆候选")
    def confirm_experience(
        project_id: str,
        candidate_id: str,
        req: ConfirmExperienceRequest,
        user=Depends(require_user_dep),
    ) -> dict[str, Any]:
        try:
            return _store().confirm_experience_memory(
                project_id,
                candidate_id,
                user_id=user.id,
                approved=req.approved,
            ).to_dict()
        except ProjectAccessDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
