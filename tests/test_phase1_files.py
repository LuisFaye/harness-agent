"""阶段 1.3（S6 基础）验收测试：附件精确覆盖率与交付物真实重开校验及运行隔离（A4、A5）。"""

from __future__ import annotations

from datetime import datetime, timezone
import io

from openpyxl import Workbook, load_workbook
from pypdf import PdfWriter
import pytest

from daily_agent.artifact_deliverables import register_run_deliverables_quietly, run_outputs_dir
from daily_agent.artifact_service import ArtifactService
from daily_agent.artifact_validate import ArtifactValidationError, inspect_artifact_bytes, validate_artifact_bytes
from daily_agent.attachment_service import AttachmentService


def _build_xlsx_bytes(sheets: dict[str, list[list]]) -> bytes:
    wb = Workbook()
    first = True
    for title, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=title)
        ws.title = title
        first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


# ---------------------------------------------------------------------------
# A4: 空白 PDF、21 表 Excel、超过 2000 行的表、多份超长附件
# ---------------------------------------------------------------------------


def test_a4_blank_pdf_21_sheet_excel_over_2000_rows_and_long_attachments(tmp_path):
    svc = AttachmentService(root=tmp_path / "attachments")

    # 1) 空白 PDF 不再误报 success，明确标记 no_readable_text
    pdf_buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(pdf_buf)
    blank_pdf = svc.save(
        filename="blank.pdf",
        content_type="application/pdf",
        content=pdf_buf.getvalue(),
        user_id="u1",
        session_id="s1",
    )
    assert blank_pdf.parse_status == "no_readable_text"
    assert blank_pdf.coverage_status == "no_readable_text"
    assert blank_pdf.coverage["meaningful_pages"] == 0
    assert "无可提取正文" in blank_pdf.parse_message

    # 2) 21 表 Excel：实际遍历 20 表，必须精确报告 20/21 并指明未读的 Sheet21
    sheets_21 = {f"Sheet{i}": [["部门", "金额"], [f"D{i}", i * 10]] for i in range(1, 22)}
    xlsx_21 = svc.save(
        filename="many_sheets.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        content=_build_xlsx_bytes(sheets_21),
        user_id="u1",
        session_id="s1",
    )
    assert xlsx_21.parse_status == "partial"
    assert xlsx_21.coverage_status == "partial"
    assert xlsx_21.coverage["total_sheets"] == 21
    assert xlsx_21.coverage["read_sheets"] == 20
    assert xlsx_21.coverage["unread_sheets"] == ["Sheet21"]
    assert "20/21" in xlsx_21.parse_message
    assert "Sheet21" in xlsx_21.parse_message

    # 3) 超过 2000 行的单表 Excel：准确标出截断位置与 partial
    big_rows = [["序号", "金额"]] + [[i, i * 2] for i in range(1, 2105)]
    xlsx_big = svc.save(
        filename="big_rows.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        content=_build_xlsx_bytes({"Orders": big_rows}),
        user_id="u1",
        session_id="s1",
    )
    assert xlsx_big.coverage_status == "partial"
    assert xlsx_big.coverage["truncated_by_row_limit"] is True
    assert xlsx_big.coverage["read_rows"] == 2000
    assert "Orders" in str(xlsx_big.coverage["cutoff_location"])

    # 4) 多份超长文本附件：分别记录单文件字符截断与本轮上下文容量截断
    long_a = svc.save(
        filename="long_a.txt",
        content_type="text/plain",
        content=("甲" * 65_000).encode("utf-8"),
        user_id="u1",
        session_id="s1",
    )
    long_b = svc.save(
        filename="long_b.txt",
        content_type="text/plain",
        content=("乙" * 50_000).encode("utf-8"),
        user_id="u1",
        session_id="s1",
    )
    assert long_a.coverage_status == "partial"
    assert long_a.coverage["truncated_by_char_limit"] is True

    ctx = svc.build_context([long_a.id, long_b.id], user_id="u1", session_id="s1")
    assert "上下文容量截断" in ctx
    assert "严禁宣称已读取全部" in ctx


# ---------------------------------------------------------------------------
# A5: 损坏 Excel（PKtest）、缺列表格、合格表重开下载、同用户双会话并发同名文件隔离
# ---------------------------------------------------------------------------


def test_a5_corrupted_missing_column_valid_xlsx_and_concurrent_session_isolation(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    svc = ArtifactService(root=tmp_path / "artifacts", workspace_root=workspace)

    # 1) 损坏 Excel（PKtest）：必须被真实重开校验拒绝
    with pytest.raises(ArtifactValidationError, match="无法作为有效 Excel 重新打开"):
        validate_artifact_bytes(b"PKtest", suffix=".xlsx", filename="broken.xlsx", max_bytes=1024 * 1024)

    # 2) 可打开但缺必需列的 Excel：区分 openable=passed 与 content_check=failed，排版明确标 unchecked
    missing_col_bytes = _build_xlsx_bytes({"汇总": [["部门", "10月"], ["华东", 100]]})
    missing_report = inspect_artifact_bytes(
        missing_col_bytes,
        suffix=".xlsx",
        filename="missing_col.xlsx",
        max_bytes=1024 * 1024,
        requirements={"required_headers": ["部门", "10月", "11月", "差额"]},
    )
    assert missing_report.openable == "passed"
    assert missing_report.content_check == "failed"
    assert missing_report.layout_check == "unchecked"
    assert any("差额" in d for d in missing_report.diagnostics)

    missing_path = workspace / "missing_col.xlsx"
    missing_path.write_bytes(missing_col_bytes)
    with pytest.raises(ArtifactValidationError, match="差额"):
        svc.register_file(
            path="missing_col.xlsx",
            user_id="u1",
            session_id="s1",
            run_id="ask-bad",
            requirements={"required_headers": ["部门", "10月", "11月", "差额"]},
        )

    # 3) 合格表：可登记、带三态校验元数据、下载后可真实重开
    valid_bytes = _build_xlsx_bytes(
        {"汇总": [["部门", "10月", "11月", "差额"], ["华东", 100, 135, "=C2-B2"]]}
    )
    dir_r1 = run_outputs_dir(workspace, "ask-run-1")
    dir_r2 = run_outputs_dir(workspace, "ask-run-2")
    dir_r1.mkdir(parents=True)
    dir_r2.mkdir(parents=True)

    # 同用户两个会话并发生成同名 report.xlsx，内容不同
    (dir_r1 / "report.xlsx").write_bytes(valid_bytes)
    valid_bytes_s2 = _build_xlsx_bytes(
        {"汇总": [["部门", "10月", "11月", "差额"], ["华北", 80, 95, "=C2-B2"]]}
    )
    (dir_r2 / "report.xlsx").write_bytes(valid_bytes_s2)

    started_iso = datetime.now(timezone.utc).isoformat()
    count_1 = register_run_deliverables_quietly(
        user_id="u1",
        session_id="session-1",
        run_id="ask-run-1",
        started_at_iso=started_iso,
        artifact_service=svc,
    )
    count_2 = register_run_deliverables_quietly(
        user_id="u1",
        session_id="session-2",
        run_id="ask-run-2",
        started_at_iso=started_iso,
        artifact_service=svc,
    )
    assert count_1 == 1 and count_2 == 1

    recs_1, _ = svc.list_records(user_id="u1", session_id="session-1", run_id="ask-run-1")
    recs_2, _ = svc.list_records(user_id="u1", session_id="session-2", run_id="ask-run-2")
    assert len(recs_1) == 1 and len(recs_2) == 1
    assert recs_1[0].validation["openable"] == "passed"
    assert recs_1[0].validation["content_check"] == "passed"
    assert recs_1[0].validation["layout_check"] == "unchecked"

    # 下载并重开，验证两个会话同名文件绝不混用
    dl1, _ = svc.download_content(recs_1[0].artifact_id, user_id="u1", session_id="session-1", run_id="ask-run-1")
    dl2, _ = svc.download_content(recs_2[0].artifact_id, user_id="u1", session_id="session-2", run_id="ask-run-2")
    wb1 = load_workbook(io.BytesIO(dl1), data_only=False)
    wb2 = load_workbook(io.BytesIO(dl2), data_only=False)
    assert wb1["汇总"]["A2"].value == "华东"
    assert wb2["汇总"]["A2"].value == "华北"
    wb1.close()
    wb2.close()
