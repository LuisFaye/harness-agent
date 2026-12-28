"""阶段 4.2 交付工作区版本管理、差异比较、安全回退与渲染状态诚实标注（D4）。

核心约定：
- 同一交付物每次生成或回退都保留完整不可变版本（v1, v2, v3...）并关联 `run_id`；
- 文本文件计算行级 diff；表格文件（.xlsx）计算行列增减与关键数值单元格变化；二进制文件提供元信息预览与下载；
- 回退产生新版本（例如从 v2 回退到 v1 会生成 v3），旧版 v1、v2 仍可完整下载；
- 无外部文档渲染器或公式引擎时，显式返回 `layout_check = "unchecked"`，禁止以可打开代替排版合格。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import difflib
import hashlib
import fcntl
import os
import tempfile
from functools import wraps
import io
import json
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from daily_agent.artifact_validate import inspect_artifact_bytes
from daily_agent.paths import AppPaths


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class DeliverableVersion:
    deliverable_id: str
    version: int
    filename: str
    suffix: str
    run_id: str
    sha256: str
    size_bytes: int
    blob_path: str
    note: str = ""
    user_id: str | None = None
    session_id: str | None = None
    source_task_id: str | None = None
    project_id: str | None = None
    artifact_id: str | None = None
    verification_status: str = "unchecked"  # passed | failed | unchecked
    rolled_back_from_version: int | None = None
    openable: str = "unchecked"
    content_check: str = "unchecked"
    layout_check: str = "unchecked"  # 无渲染器时始终诚实标为 unchecked
    diagnostics: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_public_dict(self) -> dict[str, Any]:
        data = self.to_dict()
        data.pop("blob_path", None)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DeliverableVersion":
        allowed = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in raw.items() if k in allowed}
        return cls(**filtered)


def _serialized_version_write(fn):
    @wraps(fn)
    def locked(self, deliverable_id, **kwargs):
        with (self.root / ".versions.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return fn(self, deliverable_id, **kwargs)
    return locked


class DeliverableVersionStore:
    """持久化交付物多版本存储、差异对比、权限校验与新版本式安全回退（R14/D4）。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or (AppPaths.discover().data_dir / "deliverable_versions")).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.project_access_checker = None

    @_serialized_version_write
    def save_version(
        self,
        deliverable_id: str,
        *,
        filename: str,
        content: bytes,
        run_id: str,
        note: str = "",
        rolled_back_from_version: int | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        source_task_id: str | None = None,
        project_id: str | None = None,
        artifact_id: str | None = None,
        verification_status: str = "unchecked",
    ) -> DeliverableVersion:
        if Path(deliverable_id).name != deliverable_id or deliverable_id in {"", ".", ".."}:
            raise ValueError("交付物编号不合法")
        d_dir = self.root / deliverable_id
        d_dir.mkdir(parents=True, exist_ok=True)
        versions = self.list_versions(deliverable_id)
        if project_id and (not self.project_access_checker or not self.project_access_checker(user_id, project_id)):
            raise PermissionError("项目权限失效")
        if versions and any(v.user_id != user_id or v.project_id != project_id for v in versions):
            raise PermissionError("无权向其他用户的交付物追加版本。")
        next_ver = (versions[-1].version + 1) if versions else 1
        suffix = Path(filename).suffix.lower() or ".bin"
        blob = d_dir / f"v{next_ver}{suffix}"
        blob.write_bytes(content)

        val = inspect_artifact_bytes(content, suffix=suffix, filename=filename, max_bytes=20 * 1024 * 1024)
        rec = DeliverableVersion(
            deliverable_id=deliverable_id,
            version=next_ver,
            filename=filename,
            suffix=suffix,
            run_id=run_id,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            blob_path=str(blob),
            note=note,
            user_id=user_id,
            session_id=session_id,
            source_task_id=source_task_id,
            project_id=project_id,
            artifact_id=artifact_id,
            verification_status=verification_status,
            rolled_back_from_version=rolled_back_from_version,
            openable=val.openable,
            content_check=val.content_check,
            layout_check=val.layout_check,  # 诚实标为 unchecked（未配渲染器）
            diagnostics=list(val.diagnostics),
        )
        versions.append(rec)
        with tempfile.NamedTemporaryFile(dir=d_dir, mode="w", encoding="utf-8", delete=False) as tmp:
            json.dump([v.to_dict() for v in versions], tmp, ensure_ascii=False, indent=2)
        os.replace(tmp.name, d_dir / "manifest.json")
        if artifact_id and artifact_id.isalnum():
            index = self.root / ".by-artifact"
            index.mkdir(exist_ok=True)
            (index / artifact_id).write_text(deliverable_id)
        return rec

    def resolve_id(self, deliverable_id: str, *, user_id: str) -> str:
        # 旧客户端按产物编号查询。只返回经过归属、会话和产物编号核验的映射。
        suffix = deliverable_id.rsplit("-", 1)[-1]
        if len(suffix) == 32 and suffix.isalnum():
            index = self.root / ".by-artifact" / suffix
            if index.is_file():
                target = index.read_text()
                if any(f"deliv-{v.session_id}-{v.artifact_id}" == deliverable_id
                       for v in self.list_versions(target, user_id=user_id)):
                    return target
        return deliverable_id

    def list_versions(self, deliverable_id: str, *, user_id: str | None = None) -> list[DeliverableVersion]:
        if Path(deliverable_id).name != deliverable_id or deliverable_id in {"", ".", ".."}:
            raise PermissionError("交付物编号不合法")
        manifest = self.root / deliverable_id / "manifest.json"
        if not manifest.is_file():
            return []
        data = json.loads(manifest.read_text(encoding="utf-8"))
        versions = [DeliverableVersion.from_dict(item) for item in data]
        if user_id is not None and versions:
            for pid in {v.project_id for v in versions if v.project_id is not None}:
                if not pid or not self.project_access_checker or not self.project_access_checker(user_id, pid):
                    raise PermissionError("项目访问权限已失效。")
            if not user_id or any(v.user_id != user_id for v in versions):
                raise PermissionError("无权查看该交付物的版本历史。")
        return versions

    def download_version(
        self,
        deliverable_id: str,
        version: int,
        *,
        user_id: str | None = None,
    ) -> tuple[bytes, DeliverableVersion]:
        ver = self._get_version(deliverable_id, version, user_id=user_id)
        blob = self.root / deliverable_id / f"v{ver.version}{ver.suffix}"
        if blob.is_symlink() or blob.resolve().parent != self.root / deliverable_id:
            raise PermissionError("版本文件位置无效")
        raw = blob.read_bytes()
        if hashlib.sha256(raw).hexdigest() != ver.sha256:
            raise PermissionError("版本文件校验失败")
        return raw, ver

    def rollback_to_version(
        self,
        deliverable_id: str,
        *,
        target_version: int,
        run_id: str,
        user_id: str | None = None,
    ) -> DeliverableVersion:
        """回退形成新版本，完整保留旧版与对应运行（D4/R14）。"""
        raw, target = self.download_version(deliverable_id, target_version, user_id=user_id)
        return self.save_version(
            deliverable_id,
            filename=target.filename,
            content=raw,
            run_id=run_id,
            note=f"回退至版本 v{target_version}",
            rolled_back_from_version=target_version,
            user_id=user_id if user_id is not None else target.user_id,
            session_id=target.session_id,
            source_task_id=target.source_task_id,
            project_id=target.project_id,
            artifact_id=target.artifact_id,
            verification_status=target.verification_status,
        )

    def diff_versions(
        self,
        deliverable_id: str,
        *,
        from_version: int,
        to_version: int,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """比较同一交付物两个版本：文本返回行级差异，Excel 返回行列增减与数值变化，二进制返回哈希预览（D4）。"""
        raw_a, ver_a = self.download_version(deliverable_id, from_version, user_id=user_id)
        raw_b, ver_b = self.download_version(deliverable_id, to_version, user_id=user_id)
        suffix = ver_b.suffix

        if suffix in {".txt", ".md", ".csv", ".json", ".py", ".sql"}:
            lines_a = raw_a.decode("utf-8", errors="replace").splitlines()
            lines_b = raw_b.decode("utf-8", errors="replace").splitlines()
            diff_lines = list(
                difflib.unified_diff(
                    lines_a,
                    lines_b,
                    fromfile=f"{ver_a.filename}@v{from_version}",
                    tofile=f"{ver_b.filename}@v{to_version}",
                    lineterm="",
                )
            )
            return {
                "kind": "text",
                "from_version": from_version,
                "to_version": to_version,
                "changed": ver_a.sha256 != ver_b.sha256,
                "unified_diff": diff_lines,
                "layout_check": "unchecked",
            }

        if suffix in {".xlsx", ".xlsm"}:
            return _diff_excel_bytes(raw_a, raw_b, from_version=from_version, to_version=to_version)

        return {
            "kind": "binary",
            "from_version": from_version,
            "to_version": to_version,
            "changed": ver_a.sha256 != ver_b.sha256,
            "from_size": ver_a.size_bytes,
            "to_size": ver_b.size_bytes,
            "from_sha256": ver_a.sha256[:16],
            "to_sha256": ver_b.sha256[:16],
            "layout_check": "unchecked",
            "note": "未配置文档页面渲染器，仅提供字节哈希、体积与版本下载。",
        }

    def _get_version(self, deliverable_id: str, version: int, *, user_id: str | None = None) -> DeliverableVersion:
        for item in self.list_versions(deliverable_id, user_id=user_id):
            if item.version == version:
                return item
        raise KeyError(f"交付物 {deliverable_id} 不存在版本 v{version}。")


def _diff_excel_bytes(raw_a: bytes, raw_b: bytes, *, from_version: int, to_version: int) -> dict[str, Any]:
    wb_a = load_workbook(io.BytesIO(raw_a), data_only=False)
    wb_b = load_workbook(io.BytesIO(raw_b), data_only=False)
    try:
        sheets_a = set(wb_a.sheetnames)
        sheets_b = set(wb_b.sheetnames)
        sheet_diffs: list[dict[str, Any]] = []
        for sname in sorted(sheets_a & sheets_b):
            rows_a = list(wb_a[sname].iter_rows(values_only=True))
            rows_b = list(wb_b[sname].iter_rows(values_only=True))
            cols_a = max((len(r) for r in rows_a), default=0)
            cols_b = max((len(r) for r in rows_b), default=0)
            cell_changes: list[dict[str, Any]] = []
            max_r = max(len(rows_a), len(rows_b))
            max_c = max(cols_a, cols_b)
            for r in range(max_r):
                ra = rows_a[r] if r < len(rows_a) else ()
                rb = rows_b[r] if r < len(rows_b) else ()
                for c in range(max_c):
                    va = ra[c] if c < len(ra) else None
                    vb = rb[c] if c < len(rb) else None
                    if va != vb:
                        change: dict[str, Any] = {"row": r + 1, "col": c + 1, "before": va, "after": vb}
                        if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
                            change["numeric_delta"] = round(float(vb) - float(va), 4)
                        cell_changes.append(change)
            sheet_diffs.append(
                {
                    "sheet_name": sname,
                    "row_delta": len(rows_b) - len(rows_a),
                    "col_delta": cols_b - cols_a,
                    "cell_changes": cell_changes[:50],
                    "total_cell_changes": len(cell_changes),
                }
            )
        return {
            "kind": "xlsx",
            "from_version": from_version,
            "to_version": to_version,
            "added_sheets": sorted(sheets_b - sheets_a),
            "removed_sheets": sorted(sheets_a - sheets_b),
            "sheet_diffs": sheet_diffs,
            "layout_check": "unchecked",
            "note": "未配置表格排版与公式渲染器，核对单元格内容、公式文本与行列结构差异。",
        }
    finally:
        wb_a.close()
        wb_b.close()
