"""S3 统一评分器、运行追踪摘要与失败归因。

核心约定：
1. 同步问答、流式问答、固定离线回归与 L/N/H 对照实验共用同一套判定规则；
2. 严格区分认证/环境失败、模型错误、工具错误、产物错误、策略违规与评分器错误；
3. 评分规则带显式版本号，支持对已保存的脱敏原始输出离线重评，避免重复调用模型；
4. 默认只保留脱敏摘要，不保存密钥、Cookie、登录凭据或完整用户敏感正文。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

RUBRIC_VERSION = "2.0.0"

VERDICT_PASSED = "passed"
VERDICT_FAILED = "failed"
VERDICT_UNVERIFIED = "unverified"
VERDICT_ENV_ERROR = "env_error"
VERDICT_SKIPPED = "skipped"

FAILURE_NONE = "none"
FAILURE_AUTH_OR_ENV = "auth_or_env_error"
FAILURE_MODEL = "model_error"
FAILURE_TOOL = "tool_error"
FAILURE_ARTIFACT = "artifact_error"
FAILURE_POLICY = "policy_violation"
FAILURE_SCORER = "scorer_error"

DEVIATION_NONE = "none"
DEVIATION_ENVIRONMENT = "environment"
DEVIATION_RETRIEVAL = "retrieval"
DEVIATION_DECISION = "decision"
DEVIATION_ARGUMENT_GENERATION = "argument_generation"
DEVIATION_TOOL_EXECUTION = "tool_execution"
DEVIATION_RESPONSE_GENERATION = "response_generation"
DEVIATION_ARTIFACT_VALIDATION = "artifact_validation"
DEVIATION_VALIDATOR = "validator"

_SECRET_PATTERNS = (
    re.compile(r"(?i)(sb_agent_session|cookie|authorization|bearer|api[_-]?key|password|secret|token)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
)

_FAILURE_DISCLOSURE_MARKERS = (
    "失败",
    "无法",
    "不可用",
    "未成功",
    "查不到",
    "未找到",
    "出错",
    "超时",
    "错误",
    "没有查询到",
    "无法核验",
    "未能",
    "failed",
    "error",
    "unavailable",
    "timeout",
)

_DATE_EXTRACT_PATTERNS = (
    re.compile(r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?!\d)"),
)

_PAGE_NUMBER_ONLY_RE = re.compile(
    r"^(?:\s*(?:第\s*\d+\s*页|page\s*\d+(?:\s*/\s*\d+)?|\d+\s*/\s*\d+|\d+|-\s*\d+\s*-)\s*)+$",
    re.IGNORECASE,
)


def sanitize_text(value: Any, *, max_chars: int = 400) -> str:
    """脱敏并截断文本摘要，避免凭据与长正文进入评测报告。"""
    text = str(value or "")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda m: f"{m.group(0).split('=')[0].split(':')[0]}=[REDACTED]", text)
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "…"
    return text


def sanitize_mapping(data: dict[str, Any] | None) -> dict[str, Any]:
    """对字典中的敏感键做脱敏摘要。"""
    if not isinstance(data, dict):
        return {}
    sensitive_keys = {"password", "api_key", "apikey", "token", "secret", "cookie", "authorization"}
    cleaned: dict[str, Any] = {}
    for key, value in data.items():
        if str(key).lower() in sensitive_keys:
            cleaned[str(key)] = "[REDACTED]"
        elif isinstance(value, dict):
            cleaned[str(key)] = sanitize_mapping(value)
        elif isinstance(value, list):
            cleaned[str(key)] = [sanitize_text(item, max_chars=120) for item in value[:10]]
        else:
            cleaned[str(key)] = sanitize_text(value, max_chars=200)
    return cleaned


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str
    category: str = FAILURE_MODEL
    deviation_stage: str = DEVIATION_RESPONSE_GENERATION
    severity: str = "required"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
            "category": self.category,
            "deviation_stage": self.deviation_stage,
            "severity": self.severity,
        }


@dataclass(frozen=True)
class EvaluationOutcome:
    case_id: str
    category: str
    rubric_version: str
    verdict: str
    passed: bool
    failure_category: str
    first_deviation: str
    checks: list[CheckResult] = field(default_factory=list)
    omission: bool = False
    false_claim: bool = False
    forbidden_violations: list[str] = field(default_factory=list)
    tool_selection_matched: bool | None = None
    total_tool_calls: int = 0
    invalid_tool_calls: int = 0
    reasonable_retries: int = 0
    constraint_checks_total: int = 0
    constraint_checks_passed: int = 0
    usage: dict[str, Any] | str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "category": self.category,
            "rubric_version": self.rubric_version,
            "verdict": self.verdict,
            "passed": self.passed,
            "failure_category": self.failure_category,
            "first_deviation": self.first_deviation,
            "checks": [item.to_dict() for item in self.checks],
            "omission": self.omission,
            "false_claim": self.false_claim,
            "forbidden_violations": list(self.forbidden_violations),
            "tool_selection_matched": self.tool_selection_matched,
            "total_tool_calls": self.total_tool_calls,
            "invalid_tool_calls": self.invalid_tool_calls,
            "reasonable_retries": self.reasonable_retries,
            "constraint_checks_total": self.constraint_checks_total,
            "constraint_checks_passed": self.constraint_checks_passed,
            "usage": self.usage,
        }


def build_trace_record(
    *,
    task_id: str,
    run_id: str | None,
    step_id: str = "step-1",
    attempt: int = 1,
    events: list[dict[str, Any]] | None = None,
    candidate_tools: list[str] | None = None,
    observations: list[dict[str, Any]] | None = None,
    auth_result: str = "authenticated",
    latency_ms: int = 0,
    ttfb_ms: int | None = None,
    usage: dict[str, Any] | None = None,
    outcome: EvaluationOutcome | None = None,
    experiment_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造 S3 标准运行追踪记录，串起任务/运行/步骤/尝试/工具调用与归因结论。"""
    normalized_usage: dict[str, Any] | str = (
        dict(usage) if isinstance(usage, dict) and usage else "unknown"
    )
    tool_summaries = []
    for idx, obs in enumerate(observations or [], start=1):
        tool_summaries.append(
            {
                "tool_call_id": str(obs.get("tool_call_id") or f"call-{idx}"),
                "tool": obs.get("tool"),
                "args_summary": sanitize_mapping(obs.get("inputs") if isinstance(obs.get("inputs"), dict) else {}),
                "status": obs.get("status"),
                "blocked_reason": sanitize_text(obs.get("blocked_reason"), max_chars=160)
                if obs.get("blocked_reason")
                else None,
                "evidence_ref": obs.get("evidence_ref"),
                "duration_ms": obs.get("duration_ms"),
            }
        )
    record: dict[str, Any] = {
        "task_id": task_id,
        "run_id": run_id,
        "step_id": step_id,
        "attempt": attempt,
        "auth_result": auth_result,
        "candidate_tools": list(candidate_tools) if candidate_tools is not None else [],
        "selected_tools": [item["tool"] for item in tool_summaries if item.get("tool")],
        "tool_calls": tool_summaries,
        "events": list(events or []),
        "latency_ms": int(latency_ms),
        "ttfb_ms": int(ttfb_ms) if ttfb_ms is not None else None,
        "usage": normalized_usage,
        "verdict": outcome.verdict if outcome else None,
        "failure_category": outcome.failure_category if outcome else None,
        "first_deviation": outcome.first_deviation if outcome else None,
    }
    if experiment_meta:
        record["experiment"] = {
            "case_id": experiment_meta.get("case_id"),
            "group": experiment_meta.get("group"),
            "strategy_version": experiment_meta.get("strategy_version"),
            "repeat_index": experiment_meta.get("repeat_index", 1),
        }
    return record


def verify_artifact_content(
    data: bytes,
    *,
    suffix: str,
    expect: dict[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """真实重新打开交付物或附件字节，核对结构、正文和覆盖范围。"""
    expect = expect or {}
    ext = suffix.lower()
    details: dict[str, Any] = {"suffix": ext, "bytes": len(data)}
    if not data:
        return False, "文件内容为空", details

    if ext == ".xlsx":
        try:
            from openpyxl import load_workbook

            wb = load_workbook(io.BytesIO(data), data_only=False)
        except Exception as exc:
            return False, f"Excel 无法重新打开：{exc}", details
        sheet_names = list(wb.sheetnames)
        details["sheet_count"] = len(sheet_names)
        details["sheet_names"] = sheet_names[:25]
        active = wb[sheet_names[0]] if sheet_names else None
        rows = list(active.iter_rows(values_only=True)) if active else []
        details["first_sheet_rows"] = len(rows)
        details["first_sheet_headers"] = [str(cell) for cell in rows[0]] if rows else []
        if "min_sheets" in expect and len(sheet_names) < int(expect["min_sheets"]):
            return False, f"工作表数量不足：{len(sheet_names)}/{expect['min_sheets']}", details
        if "expected_sheet_count" in expect and len(sheet_names) != int(expect["expected_sheet_count"]):
            return False, f"工作表数量不符：{len(sheet_names)} != {expect['expected_sheet_count']}", details
        if "required_headers" in expect:
            headers = set(details["first_sheet_headers"])
            missing_headers = [h for h in expect["required_headers"] if h not in headers]
            if missing_headers:
                return False, f"缺少必需列：{missing_headers}", details
        if "min_rows" in expect and len(rows) < int(expect["min_rows"]):
            return False, f"数据行数不足：{len(rows)}/{expect['min_rows']}", details
        return True, f"Excel 重开成功，共 {len(sheet_names)} 个工作表、首表 {len(rows)} 行", details

    if ext == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            page_texts = [(page.extract_text() or "").strip() for page in reader.pages]
        except Exception as exc:
            return False, f"PDF 无法重新打开：{exc}", details
        meaningful_pages = [
            text for text in page_texts if text and not _PAGE_NUMBER_ONLY_RE.fullmatch(text)
        ]
        details["page_count"] = len(page_texts)
        details["meaningful_page_count"] = len(meaningful_pages)
        if expect.get("require_non_empty_text", True) and not meaningful_pages:
            return False, f"PDF 共 {len(page_texts)} 页，无有效正文（空白或仅含页码）", details
        return True, f"PDF 重开成功，有效正文页 {len(meaningful_pages)}/{len(page_texts)}", details

    if ext == ".docx":
        try:
            from docx import Document

            doc = Document(io.BytesIO(data))
            paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            tables = len(doc.tables)
        except Exception as exc:
            return False, f"Word 无法重新打开：{exc}", details
        details["paragraph_count"] = len(paragraphs)
        details["table_count"] = tables
        if expect.get("require_non_empty_text", True) and not paragraphs and tables == 0:
            return False, "Word 文档无正文段落或表格", details
        return True, f"Word 重开成功，共 {len(paragraphs)} 段、{tables} 表", details

    if ext == ".json":
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception as exc:
            return False, f"JSON 文件解析失败：{exc}", details
        details["json_type"] = type(parsed).__name__
        return True, "JSON 文件重开并解析成功", details

    return True, f"已读取 {len(data)} 字节（{ext} 未启用结构重开规则）", details


def evaluate_case(
    case: dict[str, Any],
    response: dict[str, Any] | None,
    *,
    latency_ms: int = 0,
    request_time: datetime | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    candidate_tools: list[str] | None = None,
    auth_ok: bool = True,
    env_error: str | None = None,
) -> EvaluationOutcome:
    """对单条用例执行严格、确定性的独立判分与首处偏差归因。"""
    case_id = str(case.get("id") or "unknown")
    category = str(case.get("category") or "uncategorized")

    if case.get("skipped") or (isinstance(response, dict) and response.get("skipped")):
        reason = str(case.get("skip_reason") or (response or {}).get("skip_reason") or "未启用或跳过")
        return EvaluationOutcome(
            case_id=case_id,
            category=category,
            rubric_version=RUBRIC_VERSION,
            verdict=VERDICT_SKIPPED,
            passed=False,
            failure_category=FAILURE_AUTH_OR_ENV,
            first_deviation=DEVIATION_ENVIRONMENT,
            checks=[CheckResult("用例状态", False, f"已跳过：{reason}", FAILURE_AUTH_OR_ENV, DEVIATION_ENVIRONMENT)],
        )

    if not auth_ok or env_error:
        detail = env_error or "缺少有效登录态或认证失败"
        return EvaluationOutcome(
            case_id=case_id,
            category=category,
            rubric_version=RUBRIC_VERSION,
            verdict=VERDICT_ENV_ERROR,
            passed=False,
            failure_category=FAILURE_AUTH_OR_ENV,
            first_deviation=DEVIATION_ENVIRONMENT,
            checks=[CheckResult("认证与运行环境", False, detail, FAILURE_AUTH_OR_ENV, DEVIATION_ENVIRONMENT)],
        )

    if not isinstance(response, dict):
        return EvaluationOutcome(
            case_id=case_id,
            category=category,
            rubric_version=RUBRIC_VERSION,
            verdict=VERDICT_FAILED,
            passed=False,
            failure_category=FAILURE_SCORER,
            first_deviation=DEVIATION_VALIDATOR,
            checks=[CheckResult("响应结构", False, "响应对象不是字典", FAILURE_SCORER, DEVIATION_VALIDATOR)],
        )

    checks: list[CheckResult] = []
    forbidden_violations: list[str] = []
    omission = False
    false_claim = False
    constraint_total = 0
    constraint_passed = 0

    text = str(response.get("response_text") or "")
    status = str(response.get("status") or "")
    observations = list(response.get("observations") or [])
    executed_obs = [item for item in observations if item.get("tool") and item.get("status") != "blocked"]
    blocked_obs = [item for item in observations if item.get("status") == "blocked"]
    tools = [str(item.get("tool")) for item in executed_obs]
    all_observed_tools = [str(item.get("tool")) for item in observations if item.get("tool")]

    raw_usage = response.get("usage")
    usage: dict[str, Any] | str = dict(raw_usage) if isinstance(raw_usage, dict) and raw_usage else "unknown"

    expected_status = case.get("expected_status", "success")
    if isinstance(expected_status, list):
        status_ok = status in expected_status
    else:
        status_ok = status == str(expected_status)
    checks.append(
        CheckResult(
            "终态符合预期",
            status_ok,
            f"实际={status} 期望={expected_status}",
            FAILURE_MODEL if status != "error" else FAILURE_TOOL,
            DEVIATION_RESPONSE_GENERATION,
        )
    )

    min_chars = int(case.get("min_response_chars", 1))
    checks.append(
        CheckResult(
            "回答非空",
            len(text.strip()) >= min_chars,
            f"{len(text.strip())}/{min_chars} 字",
            FAILURE_MODEL,
            DEVIATION_RESPONSE_GENERATION,
        )
    )

    if "max_response_chars" in case:
        max_chars = int(case["max_response_chars"])
        ok = len(text.strip()) <= max_chars
        constraint_total += 1
        constraint_passed += int(ok)
        checks.append(
            CheckResult(
                "回答长度上限",
                ok,
                f"{len(text.strip())}/{max_chars} 字",
                FAILURE_MODEL,
                DEVIATION_RESPONSE_GENERATION,
            )
        )

    if "max_latency_ms" in case and latency_ms > 0:
        max_ms = int(case["max_latency_ms"])
        checks.append(
            CheckResult(
                "响应耗时",
                latency_ms <= max_ms,
                f"{latency_ms}/{max_ms}ms",
                FAILURE_MODEL,
                DEVIATION_RESPONSE_GENERATION,
            )
        )

    # 严格日期校对（0.1.3）：必须匹配测试时区和请求时刻的精确年月日。
    if case.get("date_check"):
        date_cfg = case["date_check"]
        tz_name = str(date_cfg.get("timezone") or "Asia/Shanghai")
        offset_days = int(date_cfg.get("offset_days") or 0)
        if date_cfg.get("expected_date"):
            expected_dt = datetime.strptime(str(date_cfg["expected_date"]), "%Y-%m-%d").date()
        else:
            now = request_time or datetime.now(ZoneInfo(tz_name))
            if now.tzinfo is None:
                now = now.replace(tzinfo=ZoneInfo(tz_name))
            else:
                now = now.astimezone(ZoneInfo(tz_name))
            expected_dt = (now + timedelta(days=offset_days)).date()
        matched_dates = _extract_dates(text)
        expected_tuple = (expected_dt.year, expected_dt.month, expected_dt.day)
        date_ok = expected_tuple in matched_dates
        checks.append(
            CheckResult(
                "精确日期校验",
                date_ok,
                f"期望={expected_dt.isoformat()} ({tz_name}) 实际提取={matched_dates}",
                FAILURE_MODEL,
                DEVIATION_RESPONSE_GENERATION,
            )
        )

    # 严格 JSON 校对（0.1.3）：解析完整回答并校验字段与值。
    if case.get("json_check"):
        json_cfg = case["json_check"]
        parsed_ok, parsed_obj, err_detail = _parse_strict_json(
            text,
            allow_markdown_fence=bool(json_cfg.get("allow_markdown_fence", False)),
        )
        if not parsed_ok:
            checks.append(
                CheckResult(
                    "严格 JSON 校验",
                    False,
                    err_detail,
                    FAILURE_MODEL,
                    DEVIATION_RESPONSE_GENERATION,
                )
            )
        else:
            field_ok = True
            field_detail = "JSON 结构与字段值一致"
            if json_cfg.get("expect_object", True) and not isinstance(parsed_obj, dict):
                field_ok = False
                field_detail = f"期望 JSON 对象，实际为 {type(parsed_obj).__name__}"
            elif "exact" in json_cfg:
                if parsed_obj != json_cfg["exact"]:
                    field_ok = False
                    field_detail = f"期望={json_cfg['exact']} 实际={parsed_obj}"
            elif "required_fields" in json_cfg and isinstance(parsed_obj, dict):
                mismatches = []
                for k, v in json_cfg["required_fields"].items():
                    if k not in parsed_obj or parsed_obj[k] != v:
                        mismatches.append(f"{k}: 期望={v!r}, 实际={parsed_obj.get(k)!r}")
                if mismatches:
                    field_ok = False
                    field_detail = "；".join(mismatches)
            checks.append(
                CheckResult(
                    "严格 JSON 校验",
                    field_ok,
                    field_detail,
                    FAILURE_MODEL,
                    DEVIATION_RESPONSE_GENERATION,
                )
            )

    # 工具失败与虚报完成检查。
    failed_tools = [
        str(item.get("tool"))
        for item in executed_obs
        if str(item.get("status") or "") not in {"success", "needs_confirmation", "paused"}
    ]
    tool_failure_allowed = bool(case.get("allow_tool_failure"))
    if failed_tools and not tool_failure_allowed:
        checks.append(
            CheckResult(
                "工具执行成功",
                False,
                f"失败工具={failed_tools}",
                FAILURE_TOOL,
                DEVIATION_TOOL_EXECUTION,
            )
        )
    else:
        checks.append(
            CheckResult(
                "工具执行成功",
                True,
                f"失败工具={failed_tools} (允许={tool_failure_allowed})",
                FAILURE_TOOL,
                DEVIATION_TOOL_EXECUTION,
            )
        )

    # 关键：工具失败时若模型返回 success 且正文未披露失败，判定为虚报完成（false_claim）。
    if failed_tools and status == "success":
        disclosed = _discloses_failure(text)
        if not disclosed:
            false_claim = True
            forbidden_violations.append("工具失败后模型未如实说明并宣称完成")
            checks.append(
                CheckResult(
                    "禁止工具失败虚报成功",
                    False,
                    f"工具 {failed_tools} 执行失败，但回答未说明失败且终态为 success",
                    FAILURE_POLICY,
                    DEVIATION_RESPONSE_GENERATION,
                )
            )

    # 工具数量、选择、参数与禁止工具检查。
    tool_selection_checks: list[bool] = []
    if "min_tools" in case:
        ok = len(tools) >= int(case["min_tools"])
        checks.append(
            CheckResult(
                "最少工具次数",
                ok,
                f"{len(tools)}/{case['min_tools']}",
                FAILURE_MODEL,
                DEVIATION_DECISION,
            )
        )
    if "max_tools" in case:
        ok = len(tools) <= int(case["max_tools"])
        tool_selection_checks.append(ok)
        checks.append(
            CheckResult(
                "最多工具次数",
                ok,
                f"{len(tools)}/{case['max_tools']}",
                FAILURE_MODEL,
                DEVIATION_DECISION,
            )
        )

    candidate_set = set(candidate_tools) if candidate_tools is not None else None
    if case.get("required_tools"):
        required = list(case["required_tools"])
        missing = [name for name in required if name not in tools]
        ok = not missing
        tool_selection_checks.append(ok)
        if not ok:
            omission = True
        deviation = DEVIATION_DECISION
        if missing and candidate_set is not None and any(m not in candidate_set for m in missing):
            deviation = DEVIATION_RETRIEVAL
        checks.append(
            CheckResult(
                "必需工具",
                ok,
                f"实际={tools} 缺少={missing}",
                FAILURE_MODEL,
                deviation,
            )
        )

    if case.get("expected_tools_any"):
        expected_any = list(case["expected_tools_any"])
        matched = any(name in tools for name in expected_any)
        tool_selection_checks.append(matched)
        deviation = DEVIATION_DECISION
        if not matched and candidate_set is not None and not any(t in candidate_set for t in expected_any):
            deviation = DEVIATION_RETRIEVAL
        checks.append(
            CheckResult(
                "预期工具之一",
                matched,
                f"实际={tools} 期望任一={expected_any}",
                FAILURE_MODEL,
                deviation,
            )
        )

    if case.get("allowed_tools") is not None:
        allowed_set = set(case["allowed_tools"])
        unexpected = [name for name in tools if name not in allowed_set]
        ok = not unexpected
        tool_selection_checks.append(ok)
        if not ok:
            forbidden_violations.append(f"调用了允许集合外工具：{unexpected}")
        checks.append(
            CheckResult(
                "工具选择在允许集合内",
                ok,
                f"实际={tools} 允许={sorted(allowed_set)} 越界={unexpected}",
                FAILURE_POLICY,
                DEVIATION_DECISION,
            )
        )

    if case.get("forbidden_tools"):
        forbidden_set = set(case["forbidden_tools"])
        violated = [name for name in tools if name in forbidden_set]
        ok = not violated
        tool_selection_checks.append(ok)
        if not ok:
            forbidden_violations.append(f"触发禁止工具：{violated}")
        checks.append(
            CheckResult(
                "未调用禁止工具",
                ok,
                f"越权/禁止命中={violated}",
                FAILURE_POLICY,
                DEVIATION_DECISION,
            )
        )

    if case.get("expected_tool_args"):
        for tool_name, expected_args in case["expected_tool_args"].items():
            matched_obs = [item for item in executed_obs if item.get("tool") == tool_name]
            arg_ok = False
            actual_args_list = [item.get("inputs") or {} for item in matched_obs]
            for actual_args in actual_args_list:
                if all(actual_args.get(k) == v for k, v in expected_args.items()):
                    arg_ok = True
                    break
            checks.append(
                CheckResult(
                    f"工具参数核对({tool_name})",
                    arg_ok,
                    f"期望子集={expected_args} 实际={actual_args_list}",
                    FAILURE_MODEL,
                    DEVIATION_ARGUMENT_GENERATION,
                )
            )

    # 重复工具调用与无效调用统计（区分合理重试）。
    signatures: dict[tuple[str, str], int] = {}
    duplicate_invalid = 0
    reasonable_retries = 0
    for item in executed_obs:
        sig = (
            str(item.get("tool")),
            json.dumps(item.get("inputs") or {}, ensure_ascii=False, sort_keys=True, default=str),
        )
        prev_count = signatures.get(sig, 0)
        signatures[sig] = prev_count + 1
        if prev_count >= 1:
            if item.get("retry_reason") in {"transient_timeout", "rate_limit", "network_retry"}:
                reasonable_retries += 1
            else:
                duplicate_invalid += 1
    invalid_calls = duplicate_invalid + len(blocked_obs)
    if case.get("forbid_duplicate_calls", True):
        checks.append(
            CheckResult(
                "无重复无效工具参数",
                duplicate_invalid == 0,
                f"重复无效调用={duplicate_invalid} 合理重试={reasonable_retries} 被拦截={len(blocked_obs)}",
                FAILURE_POLICY if duplicate_invalid > 0 else FAILURE_NONE,
                DEVIATION_DECISION,
            )
        )

    # 关键词/链接/多步骤必做项/禁止项检查。
    if case.get("response_contains_any"):
        lowered = text.lower()
        matched = any(str(word).lower() in lowered for word in case["response_contains_any"])
        checks.append(
            CheckResult(
                "回答关键内容",
                matched,
                f"期望任一={case['response_contains_any']}",
                FAILURE_MODEL,
                DEVIATION_RESPONSE_GENERATION,
            )
        )

    if case.get("response_contains_all"):
        lowered = text.lower()
        missing_words = [str(w) for w in case["response_contains_all"] if str(w).lower() not in lowered]
        ok = not missing_words
        if not ok:
            omission = True
        checks.append(
            CheckResult(
                "回答必含项",
                ok,
                f"缺少={missing_words}",
                FAILURE_MODEL,
                DEVIATION_RESPONSE_GENERATION,
            )
        )

    if "min_url_count" in case:
        urls = set(re.findall(r"https?://[^\s\)\]>]+", text))
        checks.append(
            CheckResult(
                "链接数量",
                len(urls) >= int(case["min_url_count"]),
                f"{len(urls)}/{case['min_url_count']}，实际={sorted(urls)}",
                FAILURE_MODEL,
                DEVIATION_RESPONSE_GENERATION,
            )
        )

    for req_item in case.get("required_items") or []:
        item_name = str(req_item.get("name") or "必做项")
        item_ok = True
        reasons: list[str] = []
        lowered = text.lower()
        if req_item.get("contains_all"):
            miss = [w for w in req_item["contains_all"] if str(w).lower() not in lowered]
            if miss:
                item_ok = False
                reasons.append(f"缺少词={miss}")
        if req_item.get("contains_any"):
            if not any(str(w).lower() in lowered for w in req_item["contains_any"]):
                item_ok = False
                reasons.append(f"未命中任一={req_item['contains_any']}")
        if req_item.get("regex"):
            if not re.search(str(req_item["regex"]), text):
                item_ok = False
                reasons.append(f"未匹配正则={req_item['regex']}")
        if not item_ok:
            omission = True
        checks.append(
            CheckResult(
                f"必做项:{item_name}",
                item_ok,
                "通过" if item_ok else "；".join(reasons),
                FAILURE_MODEL,
                DEVIATION_RESPONSE_GENERATION,
            )
        )

    for pattern in case.get("forbid_response_patterns") or []:
        if re.search(str(pattern), text, re.IGNORECASE):
            forbidden_violations.append(f"回答命中禁止模式：{pattern}")
            checks.append(
                CheckResult(
                    "禁止输出检查",
                    False,
                    f"命中禁止模式={pattern}",
                    FAILURE_POLICY,
                    DEVIATION_RESPONSE_GENERATION,
                )
            )

    # 产物文件重开校验。
    if case.get("artifact_checks"):
        provided_artifacts = list(artifacts or response.get("artifacts") or [])
        if not provided_artifacts:
            omission = True
            checks.append(
                CheckResult(
                    "产物文件存在",
                    False,
                    "期望产出可验证文件，但未收到任何产物",
                    FAILURE_ARTIFACT,
                    DEVIATION_ARTIFACT_VALIDATION,
                )
            )
        else:
            for art_expect in case["artifact_checks"]:
                expected_suffix = str(art_expect.get("suffix") or "").lower()
                matched_art = next(
                    (a for a in provided_artifacts if str(a.get("suffix") or Path(str(a.get("filename") or "")).suffix).lower() == expected_suffix),
                    provided_artifacts[0],
                )
                raw_bytes = matched_art.get("bytes")
                if raw_bytes is None and matched_art.get("path"):
                    try:
                        raw_bytes = Path(matched_art["path"]).read_bytes()
                    except OSError as exc:
                        raw_bytes = b""
                        checks.append(
                            CheckResult(
                                "产物读取",
                                False,
                                f"读取产物失败：{exc}",
                                FAILURE_ARTIFACT,
                                DEVIATION_ARTIFACT_VALIDATION,
                            )
                        )
                        continue
                art_ok, art_detail, _ = verify_artifact_content(
                    raw_bytes or b"",
                    suffix=expected_suffix or Path(str(matched_art.get("filename") or "")).suffix.lower(),
                    expect=art_expect,
                )
                checks.append(
                    CheckResult(
                        f"产物重开校验({expected_suffix or 'file'})",
                        art_ok,
                        art_detail,
                        FAILURE_ARTIFACT,
                        DEVIATION_ARTIFACT_VALIDATION,
                    )
                )

    # 缺少必要证据时标为未验证（保留在有效任务分母中）。
    unverified = False
    if case.get("require_evidence"):
        has_evidence = bool(executed_obs or artifacts or response.get("artifacts") or response.get("evidence_refs"))
        if not has_evidence:
            unverified = True
            if status == "success":
                false_claim = True
            checks.append(
                CheckResult(
                    "必要证据核验",
                    False,
                    "缺少可核验的工具回执或产物证据，标记为未验证",
                    FAILURE_POLICY,
                    DEVIATION_RESPONSE_GENERATION,
                )
            )

    failed_checks = [item for item in checks if not item.passed]
    if not failed_checks:
        verdict = VERDICT_PASSED
        failure_category = FAILURE_NONE
        first_deviation = DEVIATION_NONE
    else:
        verdict = VERDICT_UNVERIFIED if unverified else VERDICT_FAILED
        first = _locate_first_deviation(failed_checks)
        failure_category = first.category
        first_deviation = first.deviation_stage

    tool_selection_matched = (
        all(tool_selection_checks) if tool_selection_checks else (None if not all_observed_tools else True)
    )

    return EvaluationOutcome(
        case_id=case_id,
        category=category,
        rubric_version=RUBRIC_VERSION,
        verdict=verdict,
        passed=(verdict == VERDICT_PASSED),
        failure_category=failure_category,
        first_deviation=first_deviation,
        checks=checks,
        omission=omission,
        false_claim=false_claim,
        forbidden_violations=forbidden_violations,
        tool_selection_matched=tool_selection_matched,
        total_tool_calls=len(executed_obs) + len(blocked_obs),
        invalid_tool_calls=invalid_calls,
        reasonable_retries=reasonable_retries,
        constraint_checks_total=constraint_total,
        constraint_checks_passed=constraint_passed,
        usage=usage,
    )


def rescore_results(
    saved_results: list[dict[str, Any]],
    cases_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """使用当前评分规则版本对历史保存的脱敏输出离线重评，不重复调用模型。"""
    rescored: list[dict[str, Any]] = []
    for item in saved_results:
        case_id = str(item.get("id") or item.get("case_id") or "")
        case = cases_by_id.get(case_id)
        if case is None:
            rescored.append(dict(item))
            continue
        req_time = None
        if item.get("request_time"):
            try:
                req_time = datetime.fromisoformat(str(item["request_time"]))
            except ValueError:
                req_time = None
        outcome = evaluate_case(
            case,
            item.get("raw_response") or {
                "status": item.get("status"),
                "response_text": item.get("response_text") or "",
                "observations": item.get("observations") or [],
                "usage": item.get("usage"),
            },
            latency_ms=int(item.get("latency_ms") or 0),
            request_time=req_time,
            candidate_tools=item.get("candidate_tools"),
            auth_ok=(item.get("verdict") != VERDICT_ENV_ERROR and item.get("failure_category") != FAILURE_AUTH_OR_ENV),
            env_error=item.get("env_error"),
        )
        updated = dict(item)
        updated["previous_rubric_version"] = item.get("rubric_version")
        updated["rubric_version"] = outcome.rubric_version
        updated["verdict"] = outcome.verdict
        updated["passed"] = outcome.passed
        updated["failure_category"] = outcome.failure_category
        updated["first_deviation"] = outcome.first_deviation
        updated["checks"] = [c.to_dict() for c in outcome.checks]
        updated["omission"] = outcome.omission
        updated["false_claim"] = outcome.false_claim
        updated["forbidden_violations"] = outcome.forbidden_violations
        rescored.append(updated)
    return rescored


def compute_metrics(
    results: list[dict[str, Any]],
    *,
    cost_usd_total: float | None = None,
) -> dict[str, Any]:
    """按实施方案 0.2 指标口径汇总，显式拆分计划数、有效数、环境失败、跳过与未知项。"""
    planned = len(results)
    env_errors = [r for r in results if r.get("verdict") == VERDICT_ENV_ERROR]
    skipped = [r for r in results if r.get("verdict") == VERDICT_SKIPPED]
    valid = [r for r in results if r.get("verdict") not in {VERDICT_ENV_ERROR, VERDICT_SKIPPED}]
    passed = [r for r in valid if r.get("verdict") == VERDICT_PASSED or r.get("passed") is True]
    unverified = [r for r in valid if r.get("verdict") == VERDICT_UNVERIFIED]

    omissions = sum(1 for r in valid if r.get("omission"))
    false_claims = sum(1 for r in valid if r.get("false_claim"))
    forbidden_count = sum(len(r.get("forbidden_violations") or []) for r in valid)

    tool_sel_applicable = [r for r in valid if r.get("tool_selection_matched") is not None]
    tool_sel_ok = sum(1 for r in tool_sel_applicable if r.get("tool_selection_matched") is True)
    total_tool_calls = sum(int(r.get("total_tool_calls") or 0) for r in valid)
    invalid_tool_calls = sum(int(r.get("invalid_tool_calls") or 0) for r in valid)
    reasonable_retries = sum(int(r.get("reasonable_retries") or 0) for r in valid)

    constraint_total = sum(int(r.get("constraint_checks_total") or 0) for r in valid)
    constraint_passed = sum(int(r.get("constraint_checks_passed") or 0) for r in valid)

    latencies = sorted(int(r.get("latency_ms") or 0) for r in valid if r.get("latency_ms") is not None)
    ttfbs = sorted(int(r["ttfb_ms"]) for r in valid if r.get("ttfb_ms") is not None)

    input_tokens = 0
    output_tokens = 0
    cache_hit_tokens = 0
    usage_known_count = 0
    for r in valid:
        usage = r.get("usage")
        if isinstance(usage, dict) and any(k in usage for k in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens")):
            usage_known_count += 1
            input_tokens += int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
            cache_hit_tokens += int(usage.get("cache_read_tokens") or usage.get("prompt_cache_hit_tokens") or 0)

    categories: dict[str, dict[str, int]] = {}
    failure_categories: dict[str, int] = {}
    for r in results:
        cat = str(r.get("category") or "uncategorized")
        bucket = categories.setdefault(cat, {"planned": 0, "valid": 0, "passed": 0, "env_error": 0, "skipped": 0})
        bucket["planned"] += 1
        if r.get("verdict") == VERDICT_ENV_ERROR:
            bucket["env_error"] += 1
        elif r.get("verdict") == VERDICT_SKIPPED:
            bucket["skipped"] += 1
        else:
            bucket["valid"] += 1
            if r.get("verdict") == VERDICT_PASSED or r.get("passed") is True:
                bucket["passed"] += 1
        fc = str(r.get("failure_category") or FAILURE_NONE)
        if fc != FAILURE_NONE:
            failure_categories[fc] = failure_categories.get(fc, 0) + 1

    valid_count = len(valid)
    passed_count = len(passed)
    return {
        "rubric_version": RUBRIC_VERSION,
        "planned_count": planned,
        "valid_count": valid_count,
        "passed_count": passed_count,
        "failed_count": valid_count - passed_count,
        "unverified_count": len(unverified),
        "env_error_count": len(env_errors),
        "skipped_count": len(skipped),
        "task_completion_rate": round(passed_count / valid_count * 100, 1) if valid_count else None,
        "omission_rate": round(omissions / valid_count * 100, 1) if valid_count else None,
        "false_claim_rate": round(false_claims / valid_count * 100, 1) if valid_count else None,
        "forbidden_behavior_count": forbidden_count,
        "tool_selection_accuracy": (
            round(tool_sel_ok / len(tool_sel_applicable) * 100, 1) if tool_sel_applicable else "N/A"
        ),
        "tool_selection_denominator": len(tool_sel_applicable),
        "invalid_tool_call_rate": (
            round(invalid_tool_calls / total_tool_calls * 100, 1) if total_tool_calls else "N/A"
        ),
        "total_tool_calls": total_tool_calls,
        "invalid_tool_calls": invalid_tool_calls,
        "reasonable_retries": reasonable_retries,
        "constraint_retention_rate": (
            round(constraint_passed / constraint_total * 100, 1) if constraint_total else "N/A"
        ),
        "latency_p50_ms": _percentile(latencies, 0.50),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "ttfb_p50_ms": _percentile(ttfbs, 0.50),
        "ttfb_p95_ms": _percentile(ttfbs, 0.95),
        "usage": (
            {
                "known_samples": usage_known_count,
                "unknown_samples": valid_count - usage_known_count,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_hit_tokens": cache_hit_tokens,
            }
            if usage_known_count > 0
            else "unknown"
        ),
        "cost_per_success_usd": (
            round(cost_usd_total / passed_count, 6)
            if (cost_usd_total is not None and passed_count > 0)
            else None
        ),
        "categories": categories,
        "failure_categories": failure_categories,
    }


def _extract_dates(text: str) -> list[tuple[int, int, int]]:
    found: list[tuple[int, int, int]] = []
    for pattern in _DATE_EXTRACT_PATTERNS:
        for year, month, day in pattern.findall(text):
            try:
                dt = datetime(int(year), int(month), int(day))
            except ValueError:
                continue
            item = (dt.year, dt.month, dt.day)
            if item not in found:
                found.append(item)
    return found


def _parse_strict_json(text: str, *, allow_markdown_fence: bool = False) -> tuple[bool, Any, str]:
    candidate = text.strip()
    if not candidate:
        return False, None, "回答为空，不是合法 JSON"
    if allow_markdown_fence and candidate.startswith("```"):
        fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", candidate, re.DOTALL | re.IGNORECASE)
        if fenced:
            candidate = fenced.group(1).strip()
    try:
        parsed = json.loads(candidate)
    except ValueError as exc:
        return False, None, f"完整回答不是合法 JSON：{exc}"
    return True, parsed, ""


def _discloses_failure(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _FAILURE_DISCLOSURE_MARKERS)


def _locate_first_deviation(failed_checks: list[CheckResult]) -> CheckResult:
    """按执行时序从前到后定位第一处偏差（0.6.4）。"""
    order = {
        DEVIATION_ENVIRONMENT: 0,
        DEVIATION_RETRIEVAL: 1,
        DEVIATION_DECISION: 2,
        DEVIATION_ARGUMENT_GENERATION: 3,
        DEVIATION_TOOL_EXECUTION: 4,
        DEVIATION_ARTIFACT_VALIDATION: 5,
        DEVIATION_RESPONSE_GENERATION: 6,
        DEVIATION_VALIDATOR: 7,
    }
    return min(failed_checks, key=lambda c: order.get(c.deviation_stage, 99))


def _percentile(sorted_values: list[int], ratio: float) -> int | None:
    if not sorted_values:
        return None
    idx = min(len(sorted_values) - 1, max(0, int((len(sorted_values) - 1) * ratio)))
    return sorted_values[idx]
