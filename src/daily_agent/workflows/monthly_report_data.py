"""月报输入解析、对齐、计算与 Excel 独立核对。"""
from __future__ import annotations

import hashlib
import io
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter

def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stable_digest(payload: dict[str, Any]) -> str:
    clean = {k: v for k, v in payload.items() if k != "output_digest"}
    raw = json.dumps(clean, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _read_monthly_workbook(path: Path, *, only: set[str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    wb = load_workbook(str(path), data_only=True)
    try:
        rows: list[dict[str, Any]] = []
        sheet_names = []
        found_required_columns = False
        for sheet in wb.worksheets:
            if only is not None and sheet.title not in only:
                continue
            data = list(sheet.iter_rows(values_only=True))
            if not data:
                raise ValueError(f"工作表 {sheet.title} 为空，无法确认数据范围。")
            headers = [str(c or "").strip() for c in data[0]]
            has_dept = any(h in {"部门", "department"} for h in headers)
            has_amount = any(h in {"金额", "amount"} for h in headers)
            if has_dept and has_amount:
                found_required_columns = True
                sheet_names.append(sheet.title)
            else:
                raise ValueError(f"工作表 {sheet.title} 缺少部门或金额列。")
            for raw in data[1:]:
                if not any(cell is not None and str(cell).strip() != "" for cell in raw):
                    continue
                row_dict = dict(zip(headers, raw))
                dept = row_dict.get("部门") or row_dict.get("department")
                amount = row_dict.get("金额") if "金额" in row_dict else row_dict.get("amount")
                if not str(dept or "").strip() or amount is None:
                    raise ValueError(f"工作表 {sheet.title} 存在缺少部门或金额的行。")
                rows.append(
                    {
                        "sheet": sheet.title,
                        "department": str(dept).strip(),
                        "region": str(row_dict.get("大区") or row_dict.get("地区") or row_dict.get("region") or "").strip(),
                        "amount": float(amount),
                        "unit": str(row_dict.get("单位") or row_dict.get("unit") or "元").strip(),
                    }
                )
        if not found_required_columns:
            raise ValueError(f"工作簿 {path.name} 缺少必需列（部门/金额）")
        if not rows:
            raise ValueError(f"工作簿 {path.name} 不包含有效数据行")
        return rows, sheet_names
    finally:
        wb.close()


def _normalize_amount_yuan(value: float, unit: str) -> float:
    u = unit.strip().lower()
    if u in {"万元", "万", "10k"}:
        return round(value * 10000.0, 2)
    if u not in {"元", "人民币", "rmb", "cny", "圆"}:
        raise ValueError(f"无法识别金额单位 {unit}")
    return round(value, 2)


def _extract_region_requirement(requirements: list[str]) -> str | None:
    for req in reversed(requirements):
        if re.search(r"全部地区|全部大区|所有地区|取消地区", req):
            return None
        m = re.search(r"(?:只算|仅算|仅统计|只统计|只看|仅看|只要)\s*(华东|华北|华南|华西|华中|西南|西北|东北)", req)
        if m:
            if re.search(r"(?:和|及|、|与)(?:华[东南西北中]|西南|西北|东北)", req[m.end():]):
                raise ValueError("目前仅支持单个地区或全部地区，请明确统计范围。")
            return m.group(1)
        if re.search(r"(?:只算|仅算|仅统计|只统计|只看|仅看)", req):
            raise ValueError("无法识别限定地区，请明确统计范围。")
    return None


def _build_diff_excel_bytes(diff_payload: dict[str, Any], *, columns: list[str] | None = None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "差额汇总"
    label_a = diff_payload["period_a_label"]
    label_b = diff_payload["period_b_label"]
    headers = list(columns) if columns else ["部门", "大区", label_a, label_b, "差额"]
    ws.append(headers)
    rows = diff_payload.get("rows") or []
    for idx, row in enumerate(rows, start=2):
        values: list[Any] = []
        for col in headers:
            if col == "部门":
                values.append(row["department"])
            elif col == "大区":
                values.append(row["region"])
            elif col == label_a:
                values.append(row["period_a"])
            elif col == label_b:
                values.append(row["period_b"])
            elif col == "差额":
                if label_a in headers and label_b in headers:
                    col_a = chr(ord("A") + headers.index(label_a))
                    col_b = chr(ord("A") + headers.index(label_b))
                    if diff_payload.get("reverse"):
                        col_a, col_b = col_b, col_a
                    values.append(f"={col_b}{idx}-{col_a}{idx}")
                else:
                    values.append(row["diff"])
            elif col in {"变化率", "增幅"}:
                base = float(row["period_a"] or 0.0)
                values.append(round((row["diff"] / base) * 100.0, 2) if base else 0.0)
            else:
                values.append(row.get(col, ""))
        ws.append(values)

    total_row = len(rows) + 2
    totals: list[Any] = []
    for col_idx, col in enumerate(headers):
        col_letter = chr(ord("A") + col_idx)
        if col == "部门":
            totals.append("合计")
        elif col == "大区":
            totals.append(diff_payload.get("region_filter") or "全部")
        elif col in {label_a, label_b, "差额"}:
            totals.append(f"=SUM({col_letter}2:{col_letter}{total_row - 1})" if rows else 0.0)
        else:
            totals.append("")
    ws.append(totals)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _build_traceable_conclusions(diff_payload: dict[str, Any]) -> list[str]:
    rows = diff_payload.get("rows") or []
    scope_label = diff_payload.get("region_filter") or "全部大区"
    total_diff = float(diff_payload.get("total_diff") or 0.0)
    top_gain = max(rows, key=lambda r: r["diff"]) if rows else None
    unmatched = diff_payload.get("unmatched_rows") or []
    c1 = f"口径「{scope_label}」两期总差额为 {total_diff:+.2f} 元（{diff_payload['period_a_label']} {diff_payload['sum_a']:.2f} → {diff_payload['period_b_label']} {diff_payload['sum_b']:.2f}）。"
    if diff_payload.get("reverse"):
        c1 += " 按 A 减 B 计算。"
    c2 = (
        f"差额最大的部门是 {top_gain['department']}（{top_gain['region']}），差额 {top_gain['diff']:+.2f} 元。"
        if top_gain
        else "当前口径下无部门数据。"
    )
    c3 = (
        f"未匹配部门共 {len(unmatched)} 项：{'、'.join(unmatched)}，已显式保留核对。"
        if unmatched
        else f"覆盖全部 {len(rows)} 个对齐部门，未发现跨期孤立部门，分部门差额之和与总差额一致。"
    )
    return [c1, c2, c3]

def sheet_names(path: Path) -> list[str]:
    book = load_workbook(path, read_only=True)
    try:
        return list(book.sheetnames)
    finally:
        book.close()


def reverse_requested(requirements):
    for text in reversed(requirements):
        match = re.search(r"([AB])\s*(?:期)?\s*(?:减去?|[-−])\s*([AB])", text, re.I)
        if match:
            if match[1].upper() == match[2].upper():
                raise ValueError("差额方向必须为 A 减 B 或 B 减 A。")
            return match[1].upper() == "A"
    return False


def align(raw):
    result = {}
    for slot in ("a", "b"):
        grouped = {}
        for row in raw[slot]["rows"]:
            key = json.dumps([row["department"], row["region"]], ensure_ascii=False)
            amount = _normalize_amount_yuan(row["amount"], row["unit"])
            grouped[key] = round(grouped.get(key, 0) + amount, 2)
        result[slot] = grouped
    return result


def calculate(groups, inputs, region, reverse):
    a, b = groups["a"], groups["b"]
    rows, unmatched, diffs = [], [], {}
    sign = -1 if reverse else 1
    for key in sorted(set(a) | set(b)):
        department, area = json.loads(key)
        if region and area.removesuffix("区") != region.removesuffix("区"):
            continue
        x, y = a.get(key, 0), b.get(key, 0)
        if key not in a or key not in b:
            unmatched.append(f"{area}/{department}（仅存在于{'A' if key in a else 'B'}期）")
        diff = round(sign * (y-x), 2)
        diffs[department] = round(diffs.get(department, 0) + diff, 2)
        rows.append(dict(department=department, region=area, period_a=x, period_b=y, diff=diff))
    if not rows:
        raise ValueError("指定范围没有可核实的部门数据。")
    return dict(period_a_label=inputs.period_a_label, period_b_label=inputs.period_b_label,
                rows=rows, diffs=diffs, region_filter=region, reverse=reverse, unmatched_rows=unmatched,
                sum_a=round(sum(r["period_a"] for r in rows), 2),
                sum_b=round(sum(r["period_b"] for r in rows), 2),
                total_diff=round(sum(r["diff"] for r in rows), 2))


def source_check(raw, region, reverse):
    """用独立的十进制分组算法核对源行，避免用生成文件时的合计给自身打分。"""
    rows = {}
    for slot in ("a", "b"):
        for item in raw[slot]["rows"]:
            area = item["region"]
            if region and area.removesuffix("区") != region.removesuffix("区"):
                continue
            key = item["department"], area
            pair = rows.setdefault(key, {"period_a":Decimal(0), "period_b":Decimal(0)})
            factor = 10000 if item["unit"].lower() in {"万", "万元", "10k"} else 1
            pair["period_" + slot] += (Decimal(str(item["amount"])) * factor).quantize(Decimal("0.01"))
    result = []
    for (dept, area), pair in rows.items():
        delta = (pair["period_b"] - pair["period_a"]) * (-1 if reverse else 1)
        result.append(dict(department=dept, region=area, diff=float(delta),
                           period_a=float(pair["period_a"]), period_b=float(pair["period_b"])))
    return result, round(sum(row["diff"] for row in result), 2)


def _independent_verify_diff_excel(raw_bytes, *, expected_rows, expected_total_diff,
                                   required_headers, reverse=False, labels=None):
    try:
        book = load_workbook(io.BytesIO(raw_bytes), data_only=False)
    except Exception:
        return False, "无法打开工作簿"
    try:
        if "差额汇总" not in book.sheetnames:
            return False, "缺少差额汇总表"
        matrix = list(book["差额汇总"].values)
        if len(matrix) != len(expected_rows)+2:
            return False, "表格明细或合计行数不符"
        headers = list(matrix[0])
        if headers != required_headers or len(set(headers)) != len(headers):
            return False, "表头与要求不一致"
        labels = labels or [x for x in headers if x not in {"部门","大区","差额","变化率","增幅"}]
        if len(labels) != 2 or not {"部门","大区","差额",*labels}.issubset(headers):
            return False, "缺少部门、大区、期间金额或差额列"
        ix = {h:i for i,h in enumerate(headers)}
        col = {h:get_column_letter(i+1) for h,i in ix.items()}
        a,b = labels
        left,right = (a,b) if reverse else (b,a)
        expected = {(r["department"],r.get("region","")):r for r in expected_rows}
        total = Decimal(0)
        for n,row in enumerate(matrix[1:-1],2):
            item = expected.pop((row[ix["部门"]],row[ix["大区"]] or ""),None)
            if item is None:
                return False, "存在重复或未匹配的部门、地区"
            for h,field in ((a,"period_a"),(b,"period_b")):
                if not isinstance(row[ix[h]], (int,float)) or row[ix[h]] != item.get(field):
                    return False, f"第 {n} 行期间金额不符"
            delta = Decimal(str(row[ix[left]])) - Decimal(str(row[ix[right]]))
            if delta != Decimal(str(item["diff"])) or row[ix["差额"]] != f"={col[left]}{n}-{col[right]}{n}":
                return False, f"第 {n} 行差额或公式错误"
            total += delta
        if expected or total != Decimal(str(expected_total_diff)) or matrix[-1][ix["部门"]] != "合计":
            return False, "合计或部门范围不符"
        for h in (a, b, "差额"):
            if matrix[-1][ix[h]] != f"=SUM({col[h]}2:{col[h]}{len(matrix)-1})":
                return False, "合计公式错误"
        return True, None
    finally:
        book.close()

