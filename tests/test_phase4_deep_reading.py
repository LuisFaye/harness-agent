"""阶段 4.2 验收测试（D3、D4 及真实 21 表工作簿复验 B8）。"""

from __future__ import annotations

import io
from pathlib import Path

from openpyxl import Workbook
from pypdf import PdfWriter
import pytest

from daily_agent.artifact_versions import DeliverableVersionStore
from daily_agent.deep_file_reader import DeepFileAccessError, DeepFileReader
from daily_agent.s6_verifier_repair import DeliverableSnapshot, run_verify_and_repair


def _build_220_page_pdf(path: Path) -> Path:
    """生成 220 页真实 PDF（第 201 页嵌入目标规定，使用极简内置 Helvetica 内容流）。"""
    # 直接用最小合法 PDF 流构造 220 页带文本的 PDF（不依赖 reportlab）
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add_obj(b"")  # 1
    pages_id = add_obj(b"")  # 2
    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")  # 3

    page_ids: list[int] = []
    for p in range(1, 221):
        msg = f"Page {p} Clause 201: Travel cap is 950 RMB" if p == 201 else f"Page {p} standard content"
        stream = f"BT /F1 12 Tf 72 720 Td ({msg}) Tj ET".encode("ascii")
        content_id = add_obj(b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream")
        page_body = (
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>"
        ).encode("ascii")
        page_ids.append(add_obj(page_body))

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(f"{idx} 0 obj\n".encode("ascii"))
        buf.write(body)
        buf.write(b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(buf.getvalue())
    return path


def _build_21_sheet_2500_row_excel(path: Path) -> tuple[Path, float]:
    """生成真实 21 个工作表且含 2500 行订单数据的 Excel，返回路径与精确理论合计。"""
    wb = Workbook()
    # 第 1 个表放 2500 行订单（用于验证超越 2000 行上限的全量汇总）
    ws1 = wb.active
    ws1.title = "Sheet1"
    ws1.append(["订单号", "金额"])
    expected_sheet1_sum = 0.0
    for i in range(1, 2501):
        amt = float((i % 10) + 1)
        ws1.append([f"ORD-{i:04d}", amt])
        expected_sheet1_sum += amt

    # Sheet2..Sheet20 各 1 行（金额 10），Sheet21 放 1 行（金额 88.5）
    expected_total = expected_sheet1_sum
    for s in range(2, 22):
        ws = wb.create_sheet(title=f"Sheet{s}")
        ws.append(["订单号", "金额"])
        amt = 88.5 if s == 21 else 10.0
        ws.append([f"S{s}-001", amt])
        expected_total += amt

    wb.save(path)
    wb.close()
    return path, round(expected_total, 4)


def test_d3_page_201_sheet_21_2500_rows_interrupt_and_real_workbook_b8(tmp_path: Path):
    """D3 + 真实工作簿复验 B8：第 201 页、第 21 工作表、2500 行全量汇总与中断缺口报告。"""
    pdf_path = _build_220_page_pdf(tmp_path / "manual_220p.pdf")
    xlsx_path, expected_all_sheets_sum = _build_21_sheet_2500_row_excel(tmp_path / "orders_21sheets.xlsx")

    reader = DeepFileReader()
    f_pdf = reader.register_file(file_id="f-pdf", path=pdf_path, owner_user_id="alice")
    f_xls = reader.register_file(file_id="f-xls", path=xlsx_path, owner_user_id="alice")

    # 1) 查询第 201 页信息（超越旧页数上限）
    outline_pdf = reader.inspect_outline("f-pdf", user_id="alice")
    assert outline_pdf["total_pages"] == 220
    p201 = reader.read_pdf_pages("f-pdf", user_id="alice", file_version=f_pdf.file_version, start_page=201, end_page=201)
    assert "Clause 201: Travel cap is 950 RMB" in p201["pages"][0]["text"]
    assert p201["unread_ranges"] == ["1-200", "202-220"]

    # 2) 读取第 21 个工作表
    outline_xls = reader.inspect_outline("f-xls", user_id="alice")
    assert outline_xls["total_sheets"] == 21
    s21 = reader.read_excel_range("f-xls", user_id="alice", file_version=f_xls.file_version, sheet_name="Sheet21", start_row=1, end_row=10)
    assert s21["rows"][1] == ["S21-001", 88.5]

    # 3) 全量汇总 2500+ 行与独立计算一致
    agg_full = reader.aggregate_excel_full("f-xls", user_id="alice", file_version=f_xls.file_version, value_column_name="金额")
    assert agg_full["complete"] is True
    assert agg_full["rows_counted"] == 2520
    assert agg_full["total_sum"] == expected_all_sheets_sum

    # 4) 中断时必须精确指出缺少范围
    agg_part = reader.aggregate_excel_full(
        "f-xls",
        user_id="alice",
        file_version=f_xls.file_version,
        value_column_name="金额",
        max_rows_before_interrupt=2000,
    )
    assert agg_part["complete"] is False and agg_part["interrupted"] is True
    assert any("Sheet1:rows 2002-2501" in r for r in agg_part["missing_ranges"])
    assert any("Sheet21:全部未读" in r for r in agg_part["missing_ranges"])

    # 5) 真实 21 表工作簿复验阶段 2 B8：初次漏读 Sheet21 -> S6 调用 DeepFileReader 真实补读 Sheet21 并复算通过
    agg_first_20 = reader.aggregate_excel_full(
        "f-xls",
        user_id="alice",
        file_version=f_xls.file_version,
        value_column_name="金额",
        sheet_names=[f"Sheet{i}" for i in range(1, 21)],
    )

    def _xlsx_summary(total_val: float) -> bytes:
        wb = Workbook()
        ws = wb.active
        ws.append(["项目", "合计金额"])
        ws.append(["全表订单", total_val])
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    initial = DeliverableSnapshot(
        version=1,
        excel_bytes=_xlsx_summary(agg_first_20["total_sum"]),
        filename="orders_summary_v1.xlsx",
        total_sheets=21,
        read_sheets=[f"Sheet{i}" for i in range(1, 21)],
        unread_sheets=["Sheet21"],
        computed_total=agg_first_20["total_sum"],
        expected_total=expected_all_sheets_sum,
        required_headers=["项目", "合计金额"],
    )

    def real_repair(snap: DeliverableSnapshot, steps: tuple[str, ...]) -> DeliverableSnapshot:
        extra = reader.aggregate_excel_full(
            "f-xls",
            user_id="alice",
            file_version=f_xls.file_version,
            value_column_name="金额",
            sheet_names=list(snap.unread_sheets),
        )
        new_total = round(snap.computed_total + extra["total_sum"], 4)
        return DeliverableSnapshot(
            version=snap.version + 1,
            excel_bytes=_xlsx_summary(new_total),
            filename=f"orders_summary_v{snap.version + 1}.xlsx",
            total_sheets=21,
            read_sheets=snap.read_sheets + snap.unread_sheets,
            unread_sheets=[],
            computed_total=new_total,
            expected_total=expected_all_sheets_sum,
            required_headers=["项目", "合计金额"],
        )

    rep = run_verify_and_repair(initial_snapshot=initial, repair_fn=real_repair, max_repairs=2, enable_repair=True)
    assert rep.passed is True and rep.repair_attempts == 1 and len(rep.versions) == 2

    # 6) 撤权后立即拒绝读取
    reader.revoke_file("f-xls")
    with pytest.raises(DeepFileAccessError):
        reader.read_excel_range("f-xls", user_id="alice", file_version=f_xls.file_version, sheet_name="Sheet21")


def test_d4_deliverable_versions_excel_and_text_diff_and_rollback(tmp_path: Path):
    """D4：同一交付物两版预览、差异对比、回退形成新版并保留旧版可下载，无渲染器标为 unchecked。"""
    vstore = DeliverableVersionStore(root=tmp_path / "versions")

    def make_excel(rows: list[list]) -> bytes:
        wb = Workbook()
        ws = wb.active
        ws.title = "汇总"
        ws.append(["部门", "金额"])
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    v1 = vstore.save_version("deliv-report", filename="monthly.xlsx", content=make_excel([["华东", 100]]), run_id="run-1", note="初版")
    v2 = vstore.save_version(
        "deliv-report",
        filename="monthly.xlsx",
        content=make_excel([["华东", 135], ["华北", 80]]),
        run_id="run-2",
        note="补充华北并修正华东",
    )
    assert v1.version == 1 and v2.version == 2
    assert v2.layout_check == "unchecked"

    diff = vstore.diff_versions("deliv-report", from_version=1, to_version=2)
    assert diff["kind"] == "xlsx"
    assert diff["layout_check"] == "unchecked"
    assert diff["sheet_diffs"][0]["row_delta"] == 1
    assert any(c.get("numeric_delta") == 35.0 for c in diff["sheet_diffs"][0]["cell_changes"])

    # 回退到 v1 -> 生成 v3，旧版 v1、v2 仍完整可下载
    v3 = vstore.rollback_to_version("deliv-report", target_version=1, run_id="run-3")
    assert v3.version == 3 and v3.rolled_back_from_version == 1 and v3.sha256 == v1.sha256
    assert len(vstore.list_versions("deliv-report")) == 3
    raw_v2, meta_v2 = vstore.download_version("deliv-report", 2)
    assert meta_v2.run_id == "run-2" and len(raw_v2) > 0

    # 文本版本差异对比
    t1 = vstore.save_version("deliv-md", filename="summary.md", content="第一条结论：华东 100\n".encode("utf-8"), run_id="run-1")
    t2 = vstore.save_version("deliv-md", filename="summary.md", content="第一条结论：华东 135\n".encode("utf-8"), run_id="run-2")
    tdiff = vstore.diff_versions("deliv-md", from_version=t1.version, to_version=t2.version)
    assert tdiff["kind"] == "text" and tdiff["changed"] is True
    assert any("-第一条结论：华东 100" in line for line in tdiff["unified_diff"])
    assert any("+第一条结论：华东 135" in line for line in tdiff["unified_diff"])
