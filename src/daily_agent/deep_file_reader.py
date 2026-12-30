"""阶段 4.2 文件按需深度阅读器（突破旧页数/工作表/行数上限，满足 D3 与真实工作簿 B8 复验）。

核心设计：
1. 先提供目录与覆盖范围（`inspect_outline`），再按需开放页码读取、全文关键词搜索、表格区域读取与全量程序汇总；
2. 所有读取接口只接受已授权 `file_id` + `file_version`（版本不匹配或无授权立即拒绝），
   返回实际读取位置、未读范围与 `next_cursor`；
3. 严格区分定位题（可按页/按表定位，如第 201 页、第 21 工作表）与全量统计题
   （必须遍历全部目标区域并由程序复核合计，如 2500 行汇总，中断时精确列出缺失范围）；
4. 扫描页/空白页明确标出，不伪造识别结果。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
from pathlib import Path
from typing import Any, Callable

from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfReader

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


@dataclass(frozen=True)
class RegisteredFile:
    file_id: str
    file_version: str
    filename: str
    path: Path
    owner_user_id: str
    authorized: bool = True


class DeepFileAccessError(PermissionError):
    """未授权或文件版本不匹配。"""


class DeepFileReader:
    """授权受控的按需文件阅读与全量程序聚合工具（支持直连 AttachmentService，R14）。"""

    def __init__(self, *, attachment_service: Any | None = None) -> None:
        self._files: dict[str, RegisteredFile] = {}
        self._attachment_service = attachment_service

    def register_file(
        self,
        *,
        file_id: str,
        path: Path,
        owner_user_id: str,
        authorized: bool = True,
    ) -> RegisteredFile:
        raw = path.read_bytes()
        version = hashlib.sha256(raw).hexdigest()[:16]
        rec = RegisteredFile(
            file_id=file_id,
            file_version=version,
            filename=path.name,
            path=path,
            owner_user_id=owner_user_id,
            authorized=authorized,
        )
        self._files[file_id] = rec
        return rec

    def revoke_file(self, file_id: str) -> None:
        rec = self._files.get(file_id)
        if rec is not None:
            self._files[file_id] = RegisteredFile(
                file_id=rec.file_id,
                file_version=rec.file_version,
                filename=rec.filename,
                path=rec.path,
                owner_user_id=rec.owner_user_id,
                authorized=False,
            )

    def _require_file(self, file_id: str, *, user_id: str, file_version: str | None = None) -> RegisteredFile:
        rec = self._files.get(file_id)
        if rec is None and self._attachment_service is not None:
            try:
                att = self._attachment_service.get(file_id, user_id=user_id, session_id=None)
                p = Path(att.storage_path)
                if not p.is_file():
                    raise DeepFileAccessError("附件底层文件缺失或不可读取。")
                ver = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
                rec = RegisteredFile(
                    file_id=att.id,
                    file_version=ver,
                    filename=att.filename,
                    path=p,
                    owner_user_id=att.user_id,
                    authorized=True,
                )
            except DeepFileAccessError:
                raise
            except Exception as exc:
                raise DeepFileAccessError("无权读取该附件或附件不存在。") from exc
        if rec is None or rec.owner_user_id != user_id or not rec.authorized:
            raise DeepFileAccessError("无权读取该文件或权限已撤销。")
        if file_version is not None and rec.file_version != file_version:
            raise DeepFileAccessError(f"文件版本已变更（请求={file_version}，当前={rec.file_version}），请重新获取目录。")
        return rec

    def inspect_outline(self, file_id: str, *, user_id: str) -> dict[str, Any]:
        """先返回目录、总页数/工作表清单与行数，便于按需阅读（4.2.1）。"""
        rec = self._require_file(file_id, user_id=user_id)
        suffix = rec.path.suffix.lower()
        if suffix == ".pdf":
            reader = PdfReader(str(rec.path))
            return {
                "file_id": rec.file_id,
                "file_version": rec.file_version,
                "filename": rec.filename,
                "kind": "pdf",
                "total_pages": len(reader.pages),
                "coverage": f"共 {len(reader.pages)} 页（尚未正文读取，请按页码范围按需读取）",
            }
        if suffix in {".xlsx", ".xlsm"}:
            wb = load_workbook(rec.path, read_only=True, data_only=True)
            sheets = []
            try:
                for name in wb.sheetnames:
                    ws = wb[name]
                    sheets.append({"name": name, "max_row": int(ws.max_row or 0), "max_column": int(ws.max_column or 0)})
            finally:
                wb.close()
            return {
                "file_id": rec.file_id,
                "file_version": rec.file_version,
                "filename": rec.filename,
                "kind": "xlsx",
                "total_sheets": len(sheets),
                "sheets": sheets,
                "coverage": f"共 {len(sheets)} 个工作表",
            }
        if suffix == ".csv":
            import csv

            with rec.path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fp:
                rows = list(csv.reader(fp))
            max_cols = max((len(r) for r in rows), default=0)
            return {
                "file_id": rec.file_id,
                "file_version": rec.file_version,
                "filename": rec.filename,
                "kind": "csv",
                "total_sheets": 1,
                "sheets": [{"name": "csv", "max_row": len(rows), "max_column": max_cols}],
                "coverage": f"CSV 共 {len(rows)} 行 {max_cols} 列",
            }
        if suffix in {".txt", ".md", ".py", ".ts", ".tsx", ".js", ".json", ".yaml", ".yml", ".toml", ".sql", ".ini", ".cfg"}:
            lines = rec.path.read_text(encoding="utf-8", errors="replace").splitlines()
            return {
                "file_id": rec.file_id,
                "file_version": rec.file_version,
                "filename": rec.filename,
                "kind": "text",
                "total_lines": len(lines),
                "coverage": f"文本共 {len(lines)} 行（尚未正文读取，请按行号范围按需读取）",
            }
        if suffix in IMAGE_SUFFIXES:
            with Image.open(rec.path) as image:
                width, height = image.width, image.height
                fmt = image.format or suffix.lstrip(".")
                mode = image.mode
            return {
                "file_id": rec.file_id,
                "file_version": rec.file_version,
                "filename": rec.filename,
                "kind": "image",
                "width": width,
                "height": height,
                "format": fmt,
                "mode": mode,
                "coverage": f"图片 {width}×{height}，内容由视觉输入提供，无需按页深读。",
            }
        raise ValueError(f"暂不支持按需深读的文件类型：{suffix}")

    def read_text_lines(
        self,
        file_id: str,
        *,
        user_id: str,
        file_version: str,
        start_line: int = 1,
        end_line: int = 200,
    ) -> dict[str, Any]:
        """按 1-based 行号范围读取文本、CSV 或源码文件。"""
        rec = self._require_file(file_id, user_id=user_id, file_version=file_version)
        all_lines = rec.path.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(all_lines)
        s = max(1, int(start_line))
        e = min(total, max(s, int(end_line))) if total > 0 else 0
        numbered = [
            {"line": idx, "text": all_lines[idx - 1]}
            for idx in range(s, e + 1)
        ] if e >= s else []
        unread_ranges: list[str] = []
        if s > 1:
            unread_ranges.append(f"1-{s - 1}")
        if e < total:
            unread_ranges.append(f"{e + 1}-{total}")
        return {
            "file_id": rec.file_id,
            "file_version": rec.file_version,
            "filename": rec.filename,
            "total_lines": total,
            "read_range": f"L{s}-L{e}" if e >= s else "empty",
            "unread_ranges": unread_ranges,
            "next_cursor": {"start_line": e + 1, "end_line": min(total, e + 200)} if e < total else None,
            "lines": numbered,
        }

    def read_pdf_pages(
        self,
        file_id: str,
        *,
        user_id: str,
        file_version: str,
        start_page: int,
        end_page: int,
    ) -> dict[str, Any]:
        """按 1-based 页码范围读取 PDF，支持第 201 页等超长文档定位，并标出空白/扫描页（D3）。"""
        rec = self._require_file(file_id, user_id=user_id, file_version=file_version)
        reader = PdfReader(str(rec.path))
        total = len(reader.pages)
        s = max(1, int(start_page))
        e = min(total, max(s, int(end_page)))

        pages_out: list[dict[str, Any]] = []
        unreadable_pages: list[int] = []
        for pno in range(s, e + 1):
            text = (reader.pages[pno - 1].extract_text() or "").strip()
            if not text:
                unreadable_pages.append(pno)
            pages_out.append({"page": pno, "text": text, "readable": bool(text)})

        unread_ranges: list[str] = []
        if s > 1:
            unread_ranges.append(f"1-{s - 1}")
        if e < total:
            unread_ranges.append(f"{e + 1}-{total}")
        return {
            "file_id": rec.file_id,
            "file_version": rec.file_version,
            "total_pages": total,
            "read_range": f"{s}-{e}",
            "unread_ranges": unread_ranges,
            "next_cursor": {"start_page": e + 1, "end_page": min(total, e + 10)} if e < total else None,
            "unreadable_or_scanned_pages": unreadable_pages,
            "pages": pages_out,
        }

    def search_pdf(
        self,
        file_id: str,
        *,
        user_id: str,
        file_version: str,
        keyword: str,
        max_hits: int = 10,
    ) -> dict[str, Any]:
        """全文搜索 PDF 并返回精确页码位置。"""
        rec = self._require_file(file_id, user_id=user_id, file_version=file_version)
        reader = PdfReader(str(rec.path))
        kw = keyword.strip().lower()
        hits: list[dict[str, Any]] = []
        for idx, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if kw and kw in text.lower():
                hits.append({"page": idx, "snippet": text[:240]})
                if len(hits) >= max_hits:
                    break
        return {
            "file_id": rec.file_id,
            "file_version": rec.file_version,
            "keyword": keyword,
            "total_pages": len(reader.pages),
            "hits": hits,
        }

    def read_excel_range(
        self,
        file_id: str,
        *,
        user_id: str,
        file_version: str,
        sheet_name: str,
        start_row: int = 1,
        end_row: int = 200,
    ) -> dict[str, Any]:
        """按工作表名与行范围精确读取 Excel 或 CSV（可直接读第 21 表或第 2001-2500 行，D3）。"""
        rec = self._require_file(file_id, user_id=user_id, file_version=file_version)
        if rec.path.suffix.lower() == ".csv":
            import csv

            with rec.path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fp:
                all_rows = list(csv.reader(fp))
            total_rows = len(all_rows)
            s = max(1, int(start_row))
            e = min(total_rows, max(s, int(end_row))) if total_rows > 0 else 0
            rows = [list(r) for r in all_rows[s - 1 : e]] if e >= s else []
            unread_ranges: list[str] = []
            if s > 1:
                unread_ranges.append(f"rows 1-{s - 1}")
            if e < total_rows:
                unread_ranges.append(f"rows {e + 1}-{total_rows}")
            return {
                "file_id": rec.file_id,
                "file_version": rec.file_version,
                "sheet_name": sheet_name or "csv",
                "total_sheets": 1,
                "total_rows": total_rows,
                "read_range": f"rows {s}-{e}" if e >= s else "empty",
                "unread_ranges": unread_ranges,
                "next_cursor": {"sheet_name": sheet_name or "csv", "start_row": e + 1, "end_row": min(total_rows, e + 500)}
                if e < total_rows
                else None,
                "rows": rows,
            }
        wb = load_workbook(rec.path, read_only=True, data_only=True)
        try:
            if sheet_name not in wb.sheetnames:
                raise ValueError(f"工作表 {sheet_name} 不存在。")
            ws = wb[sheet_name]
            total_rows = int(ws.max_row or 0)
            s = max(1, int(start_row))
            e = min(total_rows, max(s, int(end_row))) if total_rows > 0 else 0
            rows: list[list[Any]] = []
            if e >= s:
                for row in ws.iter_rows(min_row=s, max_row=e, values_only=True):
                    rows.append(list(row))
            unread_ranges: list[str] = []
            if s > 1:
                unread_ranges.append(f"rows 1-{s - 1}")
            if e < total_rows:
                unread_ranges.append(f"rows {e + 1}-{total_rows}")
            return {
                "file_id": rec.file_id,
                "file_version": rec.file_version,
                "sheet_name": sheet_name,
                "total_sheets": len(wb.sheetnames),
                "total_rows": total_rows,
                "read_range": f"rows {s}-{e}" if e >= s else "empty",
                "unread_ranges": unread_ranges,
                "next_cursor": {"sheet_name": sheet_name, "start_row": e + 1, "end_row": min(total_rows, e + 500)}
                if e < total_rows
                else None,
                "rows": rows,
            }
        finally:
            wb.close()

    def aggregate_excel_full(
        self,
        file_id: str,
        *,
        user_id: str,
        file_version: str,
        value_column_name: str,
        sheet_names: list[str] | None = None,
        max_rows_before_interrupt: int | None = None,
    ) -> dict[str, Any]:
        """全量程序遍历目标工作表所有数据行并复核合计；若中途中断则明确标出缺失范围（D3）。"""
        rec = self._require_file(file_id, user_id=user_id, file_version=file_version)
        wb = load_workbook(rec.path, read_only=True, data_only=True)
        try:
            targets = list(sheet_names or wb.sheetnames)
            total_sum = 0.0
            rows_counted = 0
            per_sheet: list[dict[str, Any]] = []
            missing_ranges: list[str] = []
            interrupted = False

            for idx_s, sname in enumerate(targets):
                if sname not in wb.sheetnames:
                    missing_ranges.append(f"{sname}:工作表不存在")
                    continue
                if interrupted:
                    missing_ranges.append(f"{sname}:全部未读")
                    continue
                ws = wb[sname]
                row_iter = ws.iter_rows(values_only=True)
                headers = list(next(row_iter, ()) or ())
                try:
                    col_idx = [str(h or "").strip() for h in headers].index(value_column_name)
                except ValueError:
                    missing_ranges.append(f"{sname}:缺少列 {value_column_name}")
                    continue

                sheet_sum = 0.0
                sheet_rows = 0
                total_data_rows = max(0, int(ws.max_row or 1) - 1)
                for r_idx, row in enumerate(row_iter, start=2):
                    if max_rows_before_interrupt is not None and rows_counted >= max_rows_before_interrupt:
                        interrupted = True
                        missing_ranges.append(f"{sname}:rows {r_idx}-{int(ws.max_row or r_idx)}")
                        break
                    val = row[col_idx] if col_idx < len(row) else None
                    if val is None or val == "":
                        continue
                    sheet_sum += float(val)
                    sheet_rows += 1
                    rows_counted += 1
                per_sheet.append(
                    {
                        "sheet_name": sname,
                        "rows_counted": sheet_rows,
                        "total_data_rows": total_data_rows,
                        "sheet_sum": round(sheet_sum, 4),
                    }
                )
                total_sum += sheet_sum

            return {
                "file_id": rec.file_id,
                "file_version": rec.file_version,
                "complete": not interrupted and not missing_ranges,
                "interrupted": interrupted,
                "rows_counted": rows_counted,
                "total_sum": round(total_sum, 4),
                "per_sheet": per_sheet,
                "missing_ranges": missing_ranges,
            }
        finally:
            wb.close()
