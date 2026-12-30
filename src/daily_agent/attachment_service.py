"""会话附件的本地存储、精确覆盖率解析与 Agent 上下文组装（阶段 1.3 · S6 基础）。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import mimetypes
import re
import threading
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from docx import Document
from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfReader


MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_EXTRACTED_CHARS = 60_000
MAX_CONTEXT_CHARS = 80_000
MAX_PDF_PAGES = 200
MAX_XLSX_SHEETS = 20
MAX_XLSX_ROWS = 2000
MAX_CSV_ROWS = 1000
SUPPORTED_SUFFIXES = {
    ".txt", ".md", ".csv", ".json", ".pdf", ".docx", ".xlsx",
    ".png", ".jpg", ".jpeg", ".webp", ".gif",
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

_PAGE_NUMBER_ONLY_RE = re.compile(
    r"^(?:\s*(?:第\s*\d+\s*页|page\s*\d+(?:\s*/\s*\d+)?|\d+\s*/\s*\d+|\d+|-\s*\d+\s*-)\s*)+$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AttachmentRecord:
    id: str
    user_id: str
    session_id: str
    filename: str
    content_type: str
    size: int
    suffix: str
    storage_path: str
    extracted_text: str
    parse_status: str
    parse_message: str
    created_at: str
    coverage_status: str = "complete"  # complete | partial | no_readable_text | error
    coverage: dict[str, Any] = field(default_factory=dict)

    def to_public_dict(self, *, include_text: bool = False) -> dict[str, Any]:
        payload = {
            "id": self.id,
            "filename": self.filename,
            "content_type": self.content_type,
            "size": self.size,
            "suffix": self.suffix,
            "parse_status": self.parse_status,
            "parse_message": self.parse_message,
            "coverage_status": self.coverage_status,
            "coverage": dict(self.coverage or {}),
            "created_at": self.created_at,
            "text_preview": self.extracted_text[:500],
            "download_url": f"/attachments/{self.id}/download?session_id={self.session_id}",
        }
        if include_text:
            payload["extracted_text"] = self.extracted_text
        return payload


class AttachmentService:
    """附件保存在用户目录，不接受客户端传入任何真实文件路径。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or Path.home() / ".sb-agent" / "attachments").resolve()
        self.files_dir = self.root / "files"
        self.records_dir = self.root / "records"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def save(self, *, filename: str, content_type: str, content: bytes, user_id: str, session_id: str) -> AttachmentRecord:
        safe_name = _safe_filename(filename)
        suffix = Path(safe_name).suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            raise ValueError(f"暂不支持 {suffix or '无扩展名'} 文件。支持：{', '.join(sorted(SUPPORTED_SUFFIXES))}")
        if not content:
            raise ValueError("附件内容为空。")
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"单个附件不能超过 {MAX_ATTACHMENT_BYTES // 1024 // 1024}MB。")

        attachment_id = uuid.uuid4().hex
        namespace = _namespace(user_id, session_id)
        target_dir = self.files_dir / namespace
        target_dir.mkdir(parents=True, exist_ok=True)
        storage_path = target_dir / f"{attachment_id}{suffix}"
        storage_path.write_bytes(content)
        try:
            extracted_text, parse_status, parse_message, coverage_status, coverage = _extract_content(
                storage_path, suffix
            )
        except Exception as exc:
            extracted_text = ""
            parse_status = "error"
            parse_message = f"解析失败：{exc}"
            coverage_status = "error"
            coverage = {"error": str(exc)}

        char_truncated = len(extracted_text) > MAX_EXTRACTED_CHARS
        if char_truncated:
            coverage = {
                **coverage,
                "truncated_by_char_limit": True,
                "extracted_chars": MAX_EXTRACTED_CHARS,
                "total_extracted_chars": len(extracted_text),
            }
            if coverage_status == "complete":
                coverage_status = "partial"
            if parse_status == "success":
                parse_status = "partial"
            parse_message = (
                f"{parse_message} 正文已按字符上限截断（保留 {MAX_EXTRACTED_CHARS}/{len(extracted_text)} 字符）。"
            )
            extracted_text = extracted_text[:MAX_EXTRACTED_CHARS]
        else:
            coverage = {**coverage, "truncated_by_char_limit": False}

        record = AttachmentRecord(
            id=attachment_id,
            user_id=str(user_id or "default"),
            session_id=str(session_id or "work"),
            filename=safe_name,
            content_type=content_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream",
            size=len(content),
            suffix=suffix,
            storage_path=str(storage_path),
            extracted_text=extracted_text,
            parse_status=parse_status,
            parse_message=parse_message,
            created_at=datetime.now(timezone.utc).isoformat(),
            coverage_status=coverage_status,
            coverage=coverage,
        )
        self._write_record(record)
        return record

    def get(self, attachment_id: str, *, user_id: str, session_id: str | None = None) -> AttachmentRecord:
        record = self._read_record(attachment_id)
        if record.user_id != user_id or session_id is not None and record.session_id != session_id:
            raise ValueError("附件不存在或不属于当前会话。")
        return record

    def list_session(self, *, user_id: str, session_id: str) -> list[AttachmentRecord]:
        records = []
        for path in self.records_dir.glob("*.json"):
            try:
                record = _record_from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if record.user_id == user_id and record.session_id == session_id:
                records.append(record)
        return sorted(records, key=lambda item: item.created_at)

    def build_context(
        self,
        attachment_ids: list[str],
        *,
        user_id: str,
        session_id: str,
        vision_enabled: bool = False,
    ) -> str:
        if not attachment_ids:
            return ""
        sections = [
            "本轮附件内容（只能依据这里真实提取到的内容回答；若覆盖状态为 partial 或 no_readable_text，"
            "严禁宣称已读取全部工作表/页码/正文或给出全量汇总结论，必须明确说明未读范围）："
        ]
        if vision_enabled:
            sections.append("图片附件已直接传入视觉模型，请结合用户问题理解图片内容。")
        used_chars = 0
        for attachment_id in list(dict.fromkeys(attachment_ids))[:10]:
            record = self.get(attachment_id, user_id=user_id, session_id=session_id)
            if vision_enabled and record.suffix in IMAGE_SUFFIXES:
                continue
            remaining = MAX_CONTEXT_CHARS - used_chars
            if remaining <= 0:
                sections.append(
                    f"\n## 附件：{record.filename}\n覆盖状态：partial（因本轮上下文容量限制，未注入正文）"
                )
                continue
            context_truncated = bool(record.extracted_text and len(record.extracted_text) > remaining)
            content = record.extracted_text[:remaining] if record.extracted_text else f"[{record.parse_message}]"
            trunc_note = (
                f"\n上下文容量截断：本轮仅注入前 {remaining}/{len(record.extracted_text)} 字符，其余未读。"
                if context_truncated
                else ""
            )
            sections.append(
                f"\n## 附件：{record.filename}\n"
                f"覆盖状态：{record.coverage_status}｜解析状态：{record.parse_status}\n"
                f"读取说明：{record.parse_message}{trunc_note}\n"
                f"{content}"
            )
            used_chars += len(content)
        return "\n".join(sections)

    def build_vision_images(
        self,
        attachment_ids: list[str],
        *,
        user_id: str,
        session_id: str,
    ) -> list[Any]:
        """把图片附件转成 Agno Image，供视觉模型直接理解。"""
        try:
            from agno.media import Image as AgnoImage
        except ImportError:
            return []

        images: list[Any] = []
        for attachment_id in list(dict.fromkeys(attachment_ids))[:10]:
            record = self.get(attachment_id, user_id=user_id, session_id=session_id)
            if record.suffix not in IMAGE_SUFFIXES:
                continue
            path = Path(record.storage_path)
            if not path.is_file():
                continue
            images.append(
                AgnoImage(
                    content=path.read_bytes(),
                    mime_type=record.content_type or mimetypes.guess_type(record.filename)[0],
                    format=record.suffix.lstrip(".") or None,
                    detail="auto",
                )
            )
        return images

    def claim_legacy_user(self, old_user_id: str, new_user_id: str) -> int:
        """首位所有者接管历史附件，同时迁移按用户派生的内容目录。"""
        changed = 0
        with self._lock:
            for record_path in self.records_dir.glob("*.json"):
                try:
                    record = _record_from_dict(json.loads(record_path.read_text(encoding="utf-8")))
                    if record.user_id != old_user_id:
                        continue
                    expected_source = (
                        self.files_dir / _namespace(old_user_id, record.session_id) / f"{record.id}{record.suffix}"
                    ).resolve()
                    if Path(record.storage_path).resolve() != expected_source or not expected_source.is_file():
                        continue
                    target = (
                        self.files_dir / _namespace(new_user_id, record.session_id) / f"{record.id}{record.suffix}"
                    ).resolve()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    expected_source.replace(target)
                    migrated = replace(record, user_id=new_user_id, storage_path=str(target))
                    record_path.write_text(
                        json.dumps(asdict(migrated), ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    changed += 1
                except (OSError, TypeError, ValueError, json.JSONDecodeError):
                    continue
        return changed

    def _write_record(self, record: AttachmentRecord) -> None:
        path = self.records_dir / f"{record.id}.json"
        with self._lock:
            path.write_text(json.dumps(asdict(record), ensure_ascii=False, indent=2), encoding="utf-8")

    def _read_record(self, attachment_id: str) -> AttachmentRecord:
        if not re.fullmatch(r"[a-f0-9]{32}", str(attachment_id or "")):
            raise ValueError("附件 ID 不合法。")
        path = self.records_dir / f"{attachment_id}.json"
        if not path.exists():
            raise ValueError("附件不存在。")
        return _record_from_dict(json.loads(path.read_text(encoding="utf-8")))


def _record_from_dict(raw: dict[str, Any]) -> AttachmentRecord:
    data = dict(raw)
    if "coverage_status" not in data:
        ps = str(data.get("parse_status") or "success")
        data["coverage_status"] = "complete" if ps == "success" else ("error" if ps == "error" else "partial")
    if "coverage" not in data or not isinstance(data.get("coverage"), dict):
        data["coverage"] = {}
    return AttachmentRecord(**data)


def _safe_filename(filename: str) -> str:
    value = Path(str(filename or "attachment")).name.strip().replace("\x00", "")
    return value[:180] or "attachment"


def _namespace(user_id: str, session_id: str) -> str:
    raw = f"{user_id}\x00{session_id}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:24]


def _extract_content(path: Path, suffix: str) -> tuple[str, str, str, str, dict[str, Any]]:
    if suffix in {".txt", ".md", ".json"}:
        text = _decode_text(path.read_bytes())
        if not text.strip():
            return "", "no_readable_text", "文件内容全为空白，无可读取正文。", "no_readable_text", {"total_chars": len(text)}
        return text, "success", f"已完整提取 {len(text)} 个字符。", "complete", {"total_chars": len(text)}
    if suffix == ".csv":
        return _extract_csv(path)
    if suffix == ".pdf":
        return _extract_pdf(path)
    if suffix == ".docx":
        return _extract_docx(path)
    if suffix == ".xlsx":
        return _extract_xlsx(path)
    if suffix in IMAGE_SUFFIXES:
        return _extract_image_metadata(path)
    raise ValueError("不支持的附件类型。")


def _decode_text(content: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def _extract_csv(path: Path) -> tuple[str, str, str, str, dict[str, Any]]:
    text = _decode_text(path.read_bytes())
    all_rows = list(csv.reader(io.StringIO(text)))
    total_rows = len(all_rows)
    rows = all_rows[:MAX_CSV_ROWS]
    truncated = total_rows > MAX_CSV_ROWS
    rendered = "\n".join(" | ".join(cell.strip() for cell in row) for row in rows)
    coverage = {
        "total_rows": total_rows,
        "read_rows": len(rows),
        "truncated_by_row_limit": truncated,
        "cutoff_row": len(rows) if truncated else None,
    }
    if total_rows == 0:
        return "", "no_readable_text", "CSV 文件没有有效数据行。", "no_readable_text", coverage
    if truncated:
        return (
            rendered,
            "partial",
            f"已读取 {len(rows)}/{total_rows} 行 CSV（第 {len(rows) + 1}–{total_rows} 行未读）。",
            "partial",
            coverage,
        )
    return rendered, "success", f"已完整读取 {len(rows)} 行 CSV。", "complete", coverage


def _extract_pdf(path: Path) -> tuple[str, str, str, str, dict[str, Any]]:
    """先统计实际有效正文，再拼接页码标签；空白或仅含页码的 PDF 绝不报成功。"""
    reader = PdfReader(str(path))
    total_pages = len(reader.pages)
    target_pages = reader.pages[:MAX_PDF_PAGES]
    rendered_pages: list[str] = []
    meaningful_pages = 0

    for index, page in enumerate(target_pages, start=1):
        body = (page.extract_text() or "").strip()
        if body and not _PAGE_NUMBER_ONLY_RE.fullmatch(body):
            meaningful_pages += 1
            rendered_pages.append(f"[第 {index} 页]\n{body}")

    truncated = total_pages > MAX_PDF_PAGES
    coverage = {
        "total_pages": total_pages,
        "read_pages": len(target_pages),
        "meaningful_pages": meaningful_pages,
        "truncated_by_page_limit": truncated,
        "unread_page_range": f"{MAX_PDF_PAGES + 1}-{total_pages}" if truncated else None,
    }

    if meaningful_pages == 0:
        return (
            "",
            "no_readable_text",
            f"PDF 共 {total_pages} 页，无可提取正文（空白页或扫描件，需要 OCR/视觉识别）。",
            "no_readable_text",
            coverage,
        )
    text = "\n\n".join(rendered_pages).strip()
    if truncated:
        return (
            text,
            "partial",
            f"已读取 {len(target_pages)}/{total_pages} 页 PDF（有效正文 {meaningful_pages} 页，第 {MAX_PDF_PAGES + 1}–{total_pages} 页未读）。",
            "partial",
            coverage,
        )
    return (
        text,
        "success",
        f"已完整读取 {total_pages} 页 PDF（有效正文 {meaningful_pages} 页）。",
        "complete",
        coverage,
    )


def _extract_docx(path: Path) -> tuple[str, str, str, str, dict[str, Any]]:
    document = Document(str(path))
    lines = [paragraph.text.strip() for paragraph in document.paragraphs if paragraph.text.strip()]
    for table in document.tables:
        for row in table.rows:
            row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
            if row_text:
                lines.append(row_text)
    text = "\n".join(lines)
    coverage = {"paragraph_and_row_count": len(lines), "table_count": len(document.tables)}
    if not lines:
        return "", "no_readable_text", "Word 文档没有可读取正文或表格内容。", "no_readable_text", coverage
    return text, "success", f"已完整提取 {len(lines)} 段 Word 内容。", "complete", coverage


def _extract_xlsx(path: Path) -> tuple[str, str, str, str, dict[str, Any]]:
    """严格区分总工作表数、实际遍历表数、已读行数与未读范围，杜绝虚报全表读取。"""
    workbook = load_workbook(str(path), read_only=True, data_only=True)
    try:
        all_sheet_names = list(workbook.sheetnames)
        total_sheets = len(all_sheet_names)
        lines: list[str] = []
        row_count = 0
        read_sheet_names: list[str] = []
        truncated_by_sheet_limit = total_sheets > MAX_XLSX_SHEETS
        truncated_by_row_limit = False
        cutoff_location: str | None = None

        for sheet in workbook.worksheets[:MAX_XLSX_SHEETS]:
            read_sheet_names.append(sheet.title)
            lines.append(f"[工作表：{sheet.title}]")
            sheet_row_idx = 0
            for row in sheet.iter_rows(values_only=True):
                values = ["" if value is None else str(value) for value in row]
                if any(v.strip() for v in values):
                    sheet_row_idx += 1
                    if row_count >= MAX_XLSX_ROWS:
                        truncated_by_row_limit = True
                        cutoff_location = f"{sheet.title} 第 {sheet_row_idx} 行起未读"
                        break
                    lines.append(" | ".join(values))
                    row_count += 1
            if truncated_by_row_limit:
                break
    finally:
        workbook.close()

    unread_sheets = [name for name in all_sheet_names if name not in read_sheet_names]
    read_sheets = len(read_sheet_names)
    partial = bool(unread_sheets or truncated_by_row_limit)
    coverage = {
        "total_sheets": total_sheets,
        "read_sheets": read_sheets,
        "read_sheet_names": read_sheet_names,
        "unread_sheets": unread_sheets,
        "read_rows": row_count,
        "truncated_by_sheet_limit": truncated_by_sheet_limit,
        "truncated_by_row_limit": truncated_by_row_limit,
        "cutoff_location": cutoff_location,
    }

    if row_count == 0:
        return (
            "",
            "no_readable_text",
            f"Excel 共 {total_sheets} 个工作表，未读取到任何非空数据行。",
            "no_readable_text",
            coverage,
        )

    if partial:
        parts = [f"已读取 {read_sheets}/{total_sheets} 个工作表（共 {row_count} 行）"]
        if unread_sheets:
            preview = "、".join(unread_sheets[:5])
            suffix_more = f" 等 {len(unread_sheets)} 个" if len(unread_sheets) > 5 else ""
            parts.append(f"未读工作表：{preview}{suffix_more}")
        if cutoff_location:
            parts.append(f"行数上限截断：{cutoff_location}")
        return "\n".join(lines), "partial", "；".join(parts) + "。", "partial", coverage

    return (
        "\n".join(lines),
        "success",
        f"已完整读取 {read_sheets}/{total_sheets} 个工作表中的 {row_count} 行。",
        "complete",
        coverage,
    )


def _extract_image_metadata(path: Path) -> tuple[str, str, str, str, dict[str, Any]]:
    with Image.open(path) as image:
        width, height = image.width, image.height
        fmt = image.format or path.suffix.lstrip(".")
        mode = image.mode
        text = (
            f"图片格式：{fmt}\n"
            f"图片尺寸：{width} × {height}\n"
            f"颜色模式：{mode}"
        )
    return (
        text,
        "success",
        "图片已上传；使用视觉模型时会直接识别内容。",
        "complete",
        {"width": width, "height": height, "format": fmt, "mode": mode},
    )
