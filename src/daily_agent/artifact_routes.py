"""Artifact REST API 路由。

独立成模块是为了保持 api.py 单文件行数不超过 1000，同时让 Swagger 描述集中维护。
所有接口都从服务端登录会话取得 user_id，并按该身份校验所有权。
公开响应只含 ArtifactPublic 模型，不包含 storage_path 或任何主机绝对路径。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from daily_agent.auth_dependencies import require_user
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.artifact_models import (
    ArtifactDeleteResponse,
    ArtifactListResponse,
    ArtifactPublic,
    ArtifactRetentionRequest,
)
from daily_agent.artifact_service import (
    ArtifactNotFoundError,
    ArtifactService,
    ArtifactValidationError,
)
from daily_agent.artifact_versions import DeliverableVersionStore
from daily_agent.deep_file_reader import DeepFileAccessError, DeepFileReader


class DeliverableRollbackRequest(BaseModel):
    target_version: int = Field(..., ge=1)
    run_id: str | None = None


class AttachmentAggregateRequest(BaseModel):
    file_version: str = Field(..., min_length=1, max_length=64)
    value_column_name: str = Field(..., min_length=1, max_length=120)
    sheet_names: list[str] | None = None
    max_rows_before_interrupt: int | None = None


def register_artifact_routes(
    app: FastAPI,
    artifact_service: ArtifactService,
    *,
    deliverable_version_store: DeliverableVersionStore | None = None,
    attachment_service: Any | None = None,
) -> None:
    """在 app 上注册 Artifact、交付物多版本与深读 REST 接口（R14）。"""

    def _not_found(exc: ArtifactNotFoundError) -> HTTPException:
        """所有权校验失败或记录不存在统一返回 404，避免泄露记录是否存在。"""
        return HTTPException(
            status_code=404,
            detail={"code": "artifact_not_found", "message": str(exc)},
        )

    def _public(record) -> ArtifactPublic:
        alias = f"deliv-{record.session_id}-{record.artifact_id}"
        resolved = version_store.resolve_id(alias, user_id=record.user_id)
        return ArtifactPublic(**record.to_public_dict(), deliverable_id=resolved if resolved != alias else None)

    @app.get(
        "/artifacts",
        response_model=ArtifactListResponse,
        summary="分页查询当前用户的 Artifact",
        description=(
            "返回 user_id 名下 Artifact 的公开元数据，按创建时间倒序；"
            "session_id 与 run_id 至少提供一个。不返回正文与任何绝对路径。"
        ),
        responses={
            400: {"description": "查询参数不合法（limit/offset 越界等）"},
            422: {"description": "session_id 与 run_id 都没有提供"},
        },
    )
    def list_artifacts(
        session_id: str | None = Query(default=None, max_length=128, description="按会话 ID 精确筛选"),
        run_id: str | None = Query(default=None, max_length=128, description="按 Agent 运行 ID 精确筛选"),
        limit: int = Query(default=20, ge=1, le=100, description="本页最多返回 1-100 条"),
        offset: int = Query(default=0, ge=0, description="从第几条匹配记录开始返回"),
        user: AuthenticatedUser = Depends(require_user),
    ):
        if not session_id and not run_id:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "artifact_filter_required",
                    "message": "session_id 与 run_id 至少提供一个。",
                },
            )
        try:
            records, total = artifact_service.list_records(
                user_id=user.id,
                session_id=session_id,
                run_id=run_id,
                limit=limit,
                offset=offset,
            )
        except ArtifactValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "artifact_invalid", "message": str(exc)},
            ) from exc
        return ArtifactListResponse(
            items=[_public(record) for record in records],
            total=total,
            limit=limit,
            offset=offset,
        )

    @app.get(
        "/artifacts/{artifact_id}",
        response_model=ArtifactPublic,
        summary="按 ID 查看一条 Artifact 的公开元数据",
        description="按 user_id 所有权读取公开元数据；不返回正文、storage_path 与绝对路径。",
        responses={
            404: {"description": "产物不存在或不属于当前 user_id"},
            422: {"description": "artifact_id 不是 32 位小写十六进制字符串"},
        },
    )
    def get_artifact(
        artifact_id: str = PathParam(
            min_length=32,
            max_length=32,
            pattern=r"^[0-9a-f]{32}$",
            description="32 位小写十六进制产物 ID",
        ),
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            record = artifact_service.get(artifact_id, user_id=user.id)
        except ArtifactNotFoundError as exc:
            raise _not_found(exc) from exc
        return _public(record)

    @app.get(
        "/artifacts/{artifact_id}/download",
        summary="下载一条 Artifact 文件内容",
        description=(
            "按 user_id 所有权校验（语义与查看元数据一致）后，在服务锁内对同一受控 "
            "文件描述符完成读取与完整性校验：拒绝符号链接/非普通文件，实际字节数必须"
            "等于记录的 size，SHA-256 必须等于记录的 sha256；校验通过后返回已验证的"
            "内存字节快照，Content-Type 与附件文件名正确。内容文件缺失、被替换为符号"
            "链接或非普通文件、大小或哈希不一致时统一返回 404 "
            "artifact_content_unavailable，响应不包含任何主机绝对路径。"
        ),
        responses={
            200: {"description": "产物文件内容（已验证字节快照，Content-Type 与附件文件名正确）"},
            404: {
                "description": (
                    "产物不存在或不属于当前 user_id；或内容不可用"
                    "（缺失/符号链接/非普通文件/大小或哈希不一致）"
                )
            },
            422: {"description": "artifact_id 不是 32 位小写十六进制字符串"},
        },
    )
    def download_artifact(
        artifact_id: str = PathParam(
            min_length=32,
            max_length=32,
            pattern=r"^[0-9a-f]{32}$",
            description="32 位小写十六进制产物 ID",
        ),
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            data, record = artifact_service.download_content(artifact_id, user_id=user.id)
        except ArtifactNotFoundError as exc:
            raise _not_found(exc) from exc
        except ArtifactValidationError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "artifact_content_unavailable", "message": str(exc)},
            ) from exc
        # 与 FileResponse 相同的附件文件名编码：非 ASCII 用 RFC 5987 filename*。
        quoted_filename = quote(record.filename)
        if quoted_filename != record.filename:
            disposition = f"attachment; filename*=utf-8''{quoted_filename}"
        else:
            disposition = f'attachment; filename="{record.filename}"'
        return Response(
            content=data,
            media_type=record.content_type,
            headers={"content-disposition": disposition},
        )

    @app.patch(
        "/artifacts/{artifact_id}/retention",
        response_model=ArtifactPublic,
        summary="切换一条 Artifact 的保留状态",
        description=(
            "retained=true 时永久保留（expires_at 为 null）；retained=false 时"
            "从当前时间重新计算 30 天过期时间。返回更新后的公开记录。"
        ),
        responses={
            404: {"description": "产物不存在或不属于当前 user_id"},
            422: {"description": "artifact_id 不合法或请求体缺少 retained"},
        },
    )
    def set_artifact_retention(
        request: ArtifactRetentionRequest,
        artifact_id: str = PathParam(
            min_length=32,
            max_length=32,
            pattern=r"^[0-9a-f]{32}$",
            description="32 位小写十六进制产物 ID",
        ),
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            record = artifact_service.set_retained(
                artifact_id,
                retained=request.retained,
                user_id=user.id,
            )
        except ArtifactNotFoundError as exc:
            raise _not_found(exc) from exc
        except ArtifactValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "artifact_invalid", "message": str(exc)},
            ) from exc
        return _public(record)

    @app.delete(
        "/artifacts/{artifact_id}",
        response_model=ArtifactDeleteResponse,
        summary="硬删除一条 Artifact",
        description="按 user_id 所有权校验后同时删除内容文件与元数据；重复删除返回 404。",
        responses={
            404: {"description": "产物不存在或不属于当前 user_id"},
            422: {"description": "artifact_id 不是 32 位小写十六进制字符串"},
        },
    )
    def delete_artifact(
        artifact_id: str = PathParam(
            min_length=32,
            max_length=32,
            pattern=r"^[0-9a-f]{32}$",
            description="32 位小写十六进制产物 ID",
        ),
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            result = artifact_service.delete(artifact_id, user_id=user.id)
        except ArtifactNotFoundError as exc:
            raise _not_found(exc) from exc
        except ArtifactValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "artifact_invalid", "message": str(exc)},
            ) from exc
        return ArtifactDeleteResponse(**result)

    # ---------------- R14：逻辑交付物多版本、对比与安全回退接口 ----------------
    version_store = deliverable_version_store or DeliverableVersionStore()

    @app.get("/deliverables/{deliverable_id}/versions", tags=["deliverables"], summary="查询逻辑交付物的完整版本历史（按所有权隔离）")
    def list_deliverable_versions(
        deliverable_id: str,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            deliverable_id = version_store.resolve_id(deliverable_id, user_id=user.id)
            versions = version_store.list_versions(deliverable_id, user_id=user.id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"code": "deliverable_forbidden", "message": str(exc)}) from exc
        return {
            "deliverable_id": deliverable_id,
            "items": [v.to_public_dict() for v in versions],
            "total": len(versions),
        }

    @app.get("/deliverables/{deliverable_id}/versions/{version}/download", tags=["deliverables"], summary="按版本下载交付物文件")
    def download_deliverable_version(
        deliverable_id: str,
        version: int,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            deliverable_id = version_store.resolve_id(deliverable_id, user_id=user.id)
            raw, rec = version_store.download_version(deliverable_id, version, user_id=user.id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"code": "deliverable_forbidden", "message": str(exc)}) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"code": "deliverable_version_not_found", "message": str(exc)}) from exc
        quoted = quote(rec.filename)
        disposition = f"attachment; filename*=utf-8''{quoted}" if quoted != rec.filename else f'attachment; filename="{rec.filename}"'
        return Response(content=raw, media_type="application/octet-stream", headers={"content-disposition": disposition})

    @app.get("/deliverables/{deliverable_id}/diff", tags=["deliverables"], summary="对比同一交付物的两个版本")
    def diff_deliverable_versions(
        deliverable_id: str,
        from_version: int = Query(..., ge=1),
        to_version: int = Query(..., ge=1),
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            deliverable_id = version_store.resolve_id(deliverable_id, user_id=user.id)
            return version_store.diff_versions(
                deliverable_id,
                from_version=from_version,
                to_version=to_version,
                user_id=user.id,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"code": "deliverable_forbidden", "message": str(exc)}) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"code": "deliverable_version_not_found", "message": str(exc)}) from exc

    @app.post("/deliverables/{deliverable_id}/rollback", tags=["deliverables"], summary="回退交付物并生成新版本（保留历史版本）")
    def rollback_deliverable_version(
        deliverable_id: str,
        payload: DeliverableRollbackRequest,
        user: AuthenticatedUser = Depends(require_user),
    ):
        try:
            deliverable_id = version_store.resolve_id(deliverable_id, user_id=user.id)
            new_ver = version_store.rollback_to_version(
                deliverable_id,
                target_version=payload.target_version,
                run_id=payload.run_id or f"rollback-v{payload.target_version}",
                user_id=user.id,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"code": "deliverable_forbidden", "message": str(exc)}) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"code": "deliverable_version_not_found", "message": str(exc)}) from exc
        return {"version": new_ver.to_public_dict()}

    # ---------------- R14：上传附件按需深读与全量程序汇总接口 ----------------
    if attachment_service is not None:
        deep_reader = DeepFileReader(attachment_service=attachment_service)

        @app.get("/attachments/{attachment_id}/outline", tags=["attachments"], summary="获取已上传附件的目录、页数或工作表清单（R14）")
        def attachment_outline(
            attachment_id: str,
            user: AuthenticatedUser = Depends(require_user),
        ):
            try:
                return deep_reader.inspect_outline(attachment_id, user_id=user.id)
            except DeepFileAccessError as exc:
                raise HTTPException(status_code=403, detail={"code": "attachment_forbidden", "message": str(exc)}) from exc
            except Exception as exc:
                raise HTTPException(status_code=400, detail={"code": "attachment_outline_error", "message": str(exc)}) from exc

        @app.get("/attachments/{attachment_id}/read", tags=["attachments"], summary="按页码或工作表行范围深读附件（R14）")
        def attachment_deep_read(
            attachment_id: str,
            file_version: str = Query(..., min_length=1),
            start_page: int | None = Query(default=None, ge=1),
            end_page: int | None = Query(default=None, ge=1),
            sheet_name: str | None = Query(default=None),
            start_row: int = Query(default=1, ge=1),
            end_row: int = Query(default=200, ge=1),
            user: AuthenticatedUser = Depends(require_user),
        ):
            try:
                if sheet_name is not None:
                    return deep_reader.read_excel_range(
                        attachment_id,
                        user_id=user.id,
                        file_version=file_version,
                        sheet_name=sheet_name,
                        start_row=start_row,
                        end_row=end_row,
                    )
                if start_page is not None:
                    return deep_reader.read_pdf_pages(
                        attachment_id,
                        user_id=user.id,
                        file_version=file_version,
                        start_page=start_page,
                        end_page=end_page or start_page,
                    )
                raise ValueError("必须提供 sheet_name（Excel）或 start_page（PDF）参数。")
            except DeepFileAccessError as exc:
                raise HTTPException(status_code=403, detail={"code": "attachment_forbidden", "message": str(exc)}) from exc
            except Exception as exc:
                raise HTTPException(status_code=400, detail={"code": "attachment_read_error", "message": str(exc)}) from exc

        @app.post("/attachments/{attachment_id}/aggregate", tags=["attachments"], summary="对已上传 Excel 执行全量程序聚合与缺失范围汇报（R14）")
        def attachment_aggregate(
            attachment_id: str,
            payload: AttachmentAggregateRequest,
            user: AuthenticatedUser = Depends(require_user),
        ):
            try:
                return deep_reader.aggregate_excel_full(
                    attachment_id,
                    user_id=user.id,
                    file_version=payload.file_version,
                    value_column_name=payload.value_column_name,
                    sheet_names=payload.sheet_names,
                    max_rows_before_interrupt=payload.max_rows_before_interrupt,
                )
            except DeepFileAccessError as exc:
                raise HTTPException(status_code=403, detail={"code": "attachment_forbidden", "message": str(exc)}) from exc
            except Exception as exc:
                raise HTTPException(status_code=400, detail={"code": "attachment_aggregate_error", "message": str(exc)}) from exc
