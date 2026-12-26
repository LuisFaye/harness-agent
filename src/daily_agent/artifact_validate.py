"""Artifact 内容深度校验：文本解码、办公文档/PDF/图片真实重开与业务结构检查（阶段 1.3 · S6 基础）。

校验结论严格拆分三个独立维度：
- openable: 文件是否能真实重新打开；
- content_check: 业务内容/结构是否完整（表头、行数、有效正文等）；
- layout_check: 排版检查状态（当前无渲染引擎时明确标为 unchecked，不冒充已检查）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import json
import re
from typing import Any

from docx import Document
from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfReader

from daily_agent.artifact_models import BINARY_SUFFIXES, TEXT_SUFFIXES

_PAGE_NUMBER_ONLY_RE = re.compile(
    r"^(?:\s*(?:第\s*\d+\s*页|page\s*\d+(?:\s*/\s*\d+)?|\d+\s*/\s*\d+|\d+|-\s*\d+\s*-)\s*)+$",
    re.IGNORECASE,
)


class ArtifactValidationError(ValueError):
    """输入不合法（格式、大小、路径、无法重开、内容缺失等）时抛出，映射为 400。"""


@dataclass(frozen=True)
class ArtifactValidationReport:
    openable: str  # passed | failed
    content_check: str  # passed | failed | unverified
    layout_check: str  # unchecked | passed | failed
    overall_status: str  # verified | warning | failed
    diagnostics: tuple[str, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "openable": self.openable,
            "content_check": self.content_check,
            "layout_check": self.layout_check,
            "overall_status": self.overall_status,
            "diagnostics": list(self.diagnostics),
            "metrics": dict(self.metrics),
        }


def inspect_artifact_bytes(
    data: bytes,
    *,
    suffix: str,
    filename: str,
    max_bytes: int,
    requirements: dict[str, Any] | None = None,
) -> ArtifactValidationReport:
    """对产物字节执行真实重开与业务内容检查，返回结构化三态报告（不吞错）。"""
    ext = suffix.lower()
    req = requirements or {}

    if not data:
        return ArtifactValidationReport(
            openable="failed",
            content_check="failed",
            layout_check="unchecked",
            overall_status="failed",
            diagnostics=("文件内容为空。",),
        )
    if len(data) > max_bytes:
        return ArtifactValidationReport(
            openable="failed",
            content_check="failed",
            layout_check="unchecked",
            overall_status="failed",
            diagnostics=(f"文件超过 {max_bytes // 1024 // 1024}MB 上限。",),
        )

    if ext in TEXT_SUFFIXES:
        try:
            validate_text_bytes(data, suffix=ext, filename=filename, max_bytes=max_bytes)
        except ArtifactValidationError as exc:
            return ArtifactValidationReport(
                openable="failed",
                content_check="failed",
                layout_check="unchecked",
                overall_status="failed",
                diagnostics=(str(exc),),
            )
        text = decode_text(data)
        diagnostics: list[str] = []
        content_status = "passed"
        if not text.strip():
            content_status = "failed"
            diagnostics.append("文本内容全为空白。")
        return ArtifactValidationReport(
            openable="passed",
            content_check=content_status,
            layout_check="unchecked",
            overall_status="verified" if content_status == "passed" else "failed",
            diagnostics=tuple(diagnostics),
            metrics={"char_count": len(text), "line_count": len(text.splitlines())},
        )

    if ext not in BINARY_SUFFIXES:
        return ArtifactValidationReport(
            openable="failed",
            content_check="failed",
            layout_check="unchecked",
            overall_status="failed",
            diagnostics=(f"暂不支持 {ext} 格式。",),
        )

    try:
        validate_binary_magic(data, suffix=ext, filename=filename)
    except ArtifactValidationError as exc:
        return ArtifactValidationReport(
            openable="failed",
            content_check="failed",
            layout_check="unchecked",
            overall_status="failed",
            diagnostics=(str(exc),),
        )

    if ext == ".xlsx":
        return _inspect_xlsx(data, filename=filename, req=req)
    if ext == ".pdf":
        return _inspect_pdf(data, filename=filename, req=req)
    if ext == ".docx":
        return _inspect_docx(data, filename=filename, req=req)
    if ext in {".png", ".jpg", ".jpeg", ".webp"}:
        return _inspect_image(data, filename=filename)

    return ArtifactValidationReport(
        openable="passed",
        content_check="unverified",
        layout_check="unchecked",
        overall_status="warning",
        diagnostics=("未配置该二进制格式的内容深度校验。",),
    )


def validate_artifact_bytes(
    data: bytes,
    *,
    suffix: str,
    filename: str,
    max_bytes: int,
    requirements: dict[str, Any] | None = None,
) -> ArtifactValidationReport:
    """校验产物字节：无法真实重开或未满足必需业务要求时抛出 ArtifactValidationError。"""
    report = inspect_artifact_bytes(
        data,
        suffix=suffix,
        filename=filename,
        max_bytes=max_bytes,
        requirements=requirements,
    )
    if report.openable != "passed":
        raise ArtifactValidationError(report.diagnostics[0] if report.diagnostics else f"{filename} 无法正常打开。")
    if requirements and report.content_check == "failed":
        raise ArtifactValidationError("；".join(report.diagnostics) or f"{filename} 未通过业务内容校验。")
    return report


def _inspect_xlsx(data: bytes, *, filename: str, req: dict[str, Any]) -> ArtifactValidationReport:
    try:
        wb = load_workbook(io.BytesIO(data), data_only=False)
    except Exception as exc:
        return ArtifactValidationReport(
            openable="failed",
            content_check="failed",
            layout_check="unchecked",
            overall_status="failed",
            diagnostics=(f"{filename} 无法作为有效 Excel 重新打开：{exc}",),
        )
    try:
        sheet_names = list(wb.sheetnames)
        first = wb[sheet_names[0]] if sheet_names else None
        rows = [
            row
            for row in (first.iter_rows(values_only=True) if first is not None else [])
            if any(cell is not None and str(cell).strip() != "" for cell in row)
        ]
        headers = [str(cell).strip() for cell in rows[0]] if rows else []
        formula_count = 0
        for sheet in wb.worksheets:
            for row in sheet.iter_rows(values_only=True):
                for cell in row:
                    if isinstance(cell, str) and cell.startswith("="):
                        formula_count += 1
    finally:
        wb.close()

    diagnostics: list[str] = []
    content_status = "passed"
    if not rows:
        content_status = "failed"
        diagnostics.append("Excel 首个工作表没有有效数据行。")

    required_headers = list(req.get("required_headers") or [])
    if required_headers:
        missing = [h for h in required_headers if h not in headers]
        if missing:
            content_status = "failed"
            diagnostics.append(f"缺少必需表头列：{', '.join(missing)}")

    min_rows = int(req.get("min_rows") or 0)
    if min_rows and len(rows) < min_rows:
        content_status = "failed"
        diagnostics.append(f"有效行数不足（实际 {len(rows)} 行，要求至少 {min_rows} 行）。")

    min_sheets = int(req.get("min_sheets") or 0)
    if min_sheets and len(sheet_names) < min_sheets:
        content_status = "failed"
        diagnostics.append(f"工作表数量不足（实际 {len(sheet_names)} 个，要求至少 {min_sheets} 个）。")

    if req.get("require_formulas") and formula_count == 0:
        content_status = "failed"
        diagnostics.append("未检测到必需的 Excel 公式。")

    return ArtifactValidationReport(
        openable="passed",
        content_check=content_status,
        layout_check="unchecked",
        overall_status="verified" if content_status == "passed" else "failed",
        diagnostics=tuple(diagnostics),
        metrics={
            "sheet_count": len(sheet_names),
            "sheet_names": sheet_names[:20],
            "first_sheet_rows": len(rows),
            "headers": headers[:30],
            "formula_count": formula_count,
        },
    )


def _inspect_pdf(data: bytes, *, filename: str, req: dict[str, Any]) -> ArtifactValidationReport:
    try:
        reader = PdfReader(io.BytesIO(data))
        page_texts = [(page.extract_text() or "").strip() for page in reader.pages]
    except Exception as exc:
        return ArtifactValidationReport(
            openable="failed",
            content_check="failed",
            layout_check="unchecked",
            overall_status="failed",
            diagnostics=(f"{filename} 无法作为有效 PDF 重新打开：{exc}",),
        )
    meaningful_pages = [t for t in page_texts if t and not _PAGE_NUMBER_ONLY_RE.fullmatch(t)]
    diagnostics: list[str] = []
    content_status = "passed"
    if not page_texts:
        content_status = "failed"
        diagnostics.append("PDF 页数为 0。")
    elif not meaningful_pages:
        content_status = "failed" if req.get("require_non_empty_text") else "unverified"
        diagnostics.append(f"PDF 共 {len(page_texts)} 页，未提取到有效正文（可能为空白页或扫描件）。")
    return ArtifactValidationReport(
        openable="passed",
        content_check=content_status,
        layout_check="unchecked",
        overall_status="verified" if content_status == "passed" else ("warning" if content_status == "unverified" else "failed"),
        diagnostics=tuple(diagnostics),
        metrics={
            "page_count": len(page_texts),
            "meaningful_page_count": len(meaningful_pages),
        },
    )


def _inspect_docx(data: bytes, *, filename: str, req: dict[str, Any]) -> ArtifactValidationReport:
    try:
        doc = Document(io.BytesIO(data))
        paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        table_count = len(doc.tables)
    except Exception as exc:
        return ArtifactValidationReport(
            openable="failed",
            content_check="failed",
            layout_check="unchecked",
            overall_status="failed",
            diagnostics=(f"{filename} 无法作为有效 Word 文档重新打开：{exc}",),
        )
    diagnostics: list[str] = []
    content_status = "passed"
    if not paragraphs and table_count == 0:
        content_status = "failed"
        diagnostics.append("Word 文档不包含任何正文段落或表格。")
    required_title = str(req.get("required_title") or "").strip()
    if required_title and not any(required_title in p for p in paragraphs[:5]):
        content_status = "failed"
        diagnostics.append(f"Word 文档开头未包含必需标题：{required_title}")
    return ArtifactValidationReport(
        openable="passed",
        content_check=content_status,
        layout_check="unchecked",
        overall_status="verified" if content_status == "passed" else "failed",
        diagnostics=tuple(diagnostics),
        metrics={"paragraph_count": len(paragraphs), "table_count": table_count},
    )


def _inspect_image(data: bytes, *, filename: str) -> ArtifactValidationReport:
    try:
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
            fmt = img.format
            img.verify()
    except Exception as exc:
        return ArtifactValidationReport(
            openable="failed",
            content_check="failed",
            layout_check="unchecked",
            overall_status="failed",
            diagnostics=(f"{filename} 不是可正常打开的图片文件：{exc}",),
        )
    return ArtifactValidationReport(
        openable="passed",
        content_check="passed",
        layout_check="unchecked",
        overall_status="verified",
        metrics={"width": width, "height": height, "format": fmt},
    )


def validate_binary_magic(data: bytes, *, suffix: str, filename: str) -> None:
    """用文件头魔数确认扩展名与内容一致，防止把任意字节登记成办公文档。"""
    if suffix in {".docx", ".xlsx"}:
        if not data.startswith(b"PK"):
            raise ArtifactValidationError(f"{filename} 不是有效的 Office Open XML 文件。")
        return
    if suffix == ".pdf":
        if not data.lstrip().startswith(b"%PDF"):
            raise ArtifactValidationError(f"{filename} 不是有效的 PDF 文件。")
        return
    if suffix == ".png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ArtifactValidationError(f"{filename} 不是有效的 PNG 图片。")
        return
    if suffix in {".jpg", ".jpeg"}:
        if not data.startswith(b"\xff\xd8\xff"):
            raise ArtifactValidationError(f"{filename} 不是有效的 JPEG 图片。")
        return
    if suffix == ".webp":
        if not (data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
            raise ArtifactValidationError(f"{filename} 不是有效的 WebP 图片。")
        return
    raise ArtifactValidationError(f"暂不支持 {suffix} 格式。")


def validate_text_bytes(data: bytes, *, suffix: str, filename: str, max_bytes: int) -> None:
    """文本内容校验：非空、未超限、无 NUL、可安全解码；JSON 还必须可解析。"""
    if not data:
        raise ArtifactValidationError("内容不能为空。")
    if len(data) > max_bytes:
        raise ArtifactValidationError(
            f"文件超过 {max_bytes // 1024 // 1024}MB 上限。"
        )
    if b"\x00" in data:
        raise ArtifactValidationError(f"文件 {filename} 是二进制或包含 NUL 内容，已拒绝。")
    text = decode_text(data)
    if suffix == ".json":
        try:
            json.loads(text)
        except ValueError as exc:
            raise ArtifactValidationError(f"JSON 内容无法解析：{exc}") from exc


def decode_text(data: bytes) -> str:
    """安全解码文本：优先 UTF-8 BOM，其次 UTF-8，最后 GB18030。"""
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ArtifactValidationError("内容无法安全解码为文本（不是 UTF-8/GB18030）。")
