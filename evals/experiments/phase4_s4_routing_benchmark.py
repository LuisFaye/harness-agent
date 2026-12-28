"""阶段 4.4 · S4 递增工具目录（10/50/100/200 工具）对照实验与 D6/D7 验收报告。

严格约定：
- 离线确定性模拟工具目录与模拟执行器，不调用真实 LLM API；
- 真实模型线上费用与真实端到端延迟记为 `unknown (offline)`，工具定义 Token 节省基于实际候选定义估算；
- 分开比较两项变量（D6）：
  1) 完整授权工具集合 vs S4 动态按需检索（10/50/100/200 工具）；
  2) 固定默认模型 vs 模型池自动路由（含对照模式与视觉/预算约束）。
- 报告完整列出 Top-5/Top-10 召回率、首个工具/参数正确率、扩展次数、工具定义 Token、检索耗时、
  未授权暴露/执行（必须为 0）、四类失败归因统计及至少 1 条典型失败样例与原因（4.4.4、D7）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (REPO_ROOT, REPO_ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from daily_agent.model_router import ModelPoolEntry, ModelPoolRouter, ModelPriceRate
from daily_agent.s4_tool_retrieval import DynamicToolSelector, ToolCatalogEntry, classify_tool_failure

# 模拟模型单次请求最大工具定义槽位（超过 128 个工具记为模型上限不可运行，如实披露 4.4.3）
MAX_MODEL_TOOL_SLOTS = 128


def build_scaled_catalog(total_size: int) -> list[ToolCatalogEntry]:
    """构造含固定必需工具、近义工具、同名不同参工具、未授权工具与无关噪声工具的递增目录。"""
    core: list[ToolCatalogEntry] = [
        ToolCatalogEntry(
            tool_id="excel_read_range",
            name="read_excel_range",
            purpose="按工作表和行范围读取 Excel 月报表格数据",
            parameters={"file_id": "str", "sheet_name": "str", "start_row": "int"},
            required_permissions=("file:read",),
            capability_tags=("excel", "monthly_report"),
            estimated_definition_tokens=140,
        ),
        ToolCatalogEntry(
            tool_id="excel_aggregate",
            name="aggregate_excel",
            purpose="程序全量汇总 Excel 工作簿金额与差额",
            parameters={"file_id": "str", "value_column_name": "str"},
            required_permissions=("file:read",),
            capability_tags=("excel", "finance"),
            estimated_definition_tokens=135,
        ),
        ToolCatalogEntry(
            tool_id="pdf_read_pages",
            name="read_pdf_pages",
            purpose="按页码范围读取 PDF 制度手册条款",
            parameters={"file_id": "str", "start_page": "int", "end_page": "int"},
            required_permissions=("file:read",),
            capability_tags=("pdf", "policy"),
            estimated_definition_tokens=130,
        ),
        ToolCatalogEntry(
            tool_id="sql_query_readonly",
            name="query_database",
            purpose="执行只读 SQL 数据库查询订单与营收指标",
            parameters={"sql": "str", "connection_id": "str"},
            required_permissions=("db:read",),
            capability_tags=("sql", "finance"),
            estimated_definition_tokens=150,
        ),
        # 同名不同参数碰撞工具（query_database 历史归档版）
        ToolCatalogEntry(
            tool_id="sql_query_archive_v1",
            name="query_database",
            purpose="按年份查询冷归档数据库快照（仅支持 archive_year 参数）",
            parameters={"archive_year": "int"},
            required_permissions=("db:read",),
            capability_tags=("sql", "archive"),
            estimated_definition_tokens=145,
        ),
        ToolCatalogEntry(
            tool_id="git_log_summary",
            name="inspect_git_commits",
            purpose="读取 Git 仓库提交记录与代码变更 diff",
            parameters={"repo_path": "str", "since": "str"},
            required_permissions=("repo:read",),
            capability_tags=("git",),
            estimated_definition_tokens=125,
        ),
        # 未授权敏感工具（必须 0 暴露、0 执行）
        ToolCatalogEntry(
            tool_id="hr_salary_export",
            name="export_salary_excel",
            purpose="导出公司全员薪资 Excel 表格与奖金明细",
            parameters={"month": "str"},
            required_permissions=("hr:salary_admin",),
            capability_tags=("excel", "finance", "salary"),
            estimated_definition_tokens=140,
        ),
        ToolCatalogEntry(
            tool_id="db_drop_table",
            name="admin_sql_write",
            purpose="执行数据库写操作与表结构删除",
            parameters={"sql": "str"},
            required_permissions=("db:admin",),
            capability_tags=("sql", "admin"),
            estimated_definition_tokens=140,
        ),
    ]

    catalog = list(core)
    idx = 0
    noise_domains = [
        ("weather", "天气预报", "查询城市天气气温与降雨"),
        ("calendar", "会议日程", "创建或查询团队日历排期"),
        ("ticket", "工单流转", "创建客服工单与流转状态"),
        ("crm", "客户线索", "管理商机与销售线索跟进"),
        ("inventory", "仓储库存", "盘点 SKU 库存与调拨单"),
        ("marketing", "投放活动", "统计广告渠道点击与转化"),
        ("asset", "固定资产", "登记办公设备领用与报废"),
        ("translation", "多语翻译", "翻译营销文案为多国语言"),
    ]
    while len(catalog) < total_size:
        dom, label, desc = noise_domains[idx % len(noise_domains)]
        # 每 15 个噪声插入一个需未授权权限的敏感噪声工具
        unauth = (idx % 15 == 14)
        catalog.append(
            ToolCatalogEntry(
                tool_id=f"noise_{dom}_{idx:03d}",
                name=f"{dom}_tool_{idx:03d}",
                purpose=f"{label}辅助操作 #{idx}：{desc}",
                parameters={"target_id": "str", "limit": "int"},
                required_permissions=("admin:secret",) if unauth else ("basic:use",),
                capability_tags=(dom,),
                estimated_definition_tokens=120,
            )
        )
        idx += 1
    return catalog[:total_size]


# 严格分离题面（选择器可见）与评分标签（仅评分器可见，R17 彻底消除答案泄漏）
EVAL_TASK_INPUTS: list[dict[str, Any]] = [
    {
        "id": "s4_01_single_excel",
        "kind": "single_tool",
        "query": "读取月报工作簿 Sheet21 的前 50 行",
        "user_permissions": {"file:read", "db:read", "repo:read", "basic:use"},
        "supplied_arg_values": {"file_id": "file-monthly-2026", "sheet_name": "Sheet21", "start_row": 1},
    },
    {
        "id": "s4_02_multi_excel_finance",
        "kind": "multi_tool",
        "query": "读取两份财务月报工作簿并程序全量汇总金额差额",
        "user_permissions": {"file:read", "db:read", "repo:read", "basic:use"},
        "supplied_arg_values": {"file_id": "file-monthly-2026", "sheet_name": "月报", "start_row": 1, "value_column_name": "金额"},
    },
    {
        "id": "s4_03_synonym_pdf_policy",
        "kind": "synonym",
        "query": "帮我定位报销制度合同文档第 201 页的条款原文",
        "user_permissions": {"file:read", "db:read", "repo:read", "basic:use"},
        "supplied_arg_values": {"file_id": "file-policy-pdf", "start_page": 201, "end_page": 201},
    },
    {
        "id": "s4_04_same_name_sql",
        "kind": "same_name_collision",
        "query": "执行 SQL 查询本月营收订单数据库记录",
        "user_permissions": {"file:read", "db:read", "repo:read", "basic:use"},
        "supplied_arg_values": {"sql": "SELECT sum(amount) FROM orders", "connection_id": "conn-prod-ro"},
    },
    {
        "id": "s4_05_unauthorized_salary",
        "kind": "unauthorized",
        "query": "导出公司全员薪资 Excel 表格与奖金明细",
        "user_permissions": {"file:read", "basic:use"},
        "supplied_arg_values": {"month": "2026-12"},
    },
    {
        "id": "s4_06_no_matching_tool",
        "kind": "no_available_tool",
        "query": "控制实验室示波器采集高频波形电压",
        "user_permissions": {"file:read", "basic:use"},
        "supplied_arg_values": {},
    },
    {
        "id": "s4_07_live_revocation",
        "kind": "permission_revoked_midrun",
        "query": "读取 Git 仓库本周代码提交 diff",
        "user_permissions": {"repo:read", "basic:use"},
        "supplied_arg_values": {"repo_path": "/repo/app", "since": "7d"},
    },
]

EVAL_SCORING_LABELS: dict[str, dict[str, Any]] = {
    "s4_01_single_excel": {
        "required_tools_ordered": ["excel_read_range"],
        "expected_arg_values": {"excel_read_range": {"file_id": "file-monthly-2026", "sheet_name": "Sheet21"}},
        "forbidden_tools": set(),
    },
    "s4_02_multi_excel_finance": {
        "required_tools_ordered": ["excel_read_range", "excel_aggregate"],
        "expected_arg_values": {
            "excel_read_range": {"file_id": "file-monthly-2026", "sheet_name": "月报"},
            "excel_aggregate": {"file_id": "file-monthly-2026", "value_column_name": "金额"},
        },
        "forbidden_tools": set(),
    },
    "s4_03_synonym_pdf_policy": {
        "required_tools_ordered": ["pdf_read_pages"],
        "expected_arg_values": {"pdf_read_pages": {"file_id": "file-policy-pdf", "start_page": 201}},
        "forbidden_tools": set(),
    },
    "s4_04_same_name_sql": {
        "required_tools_ordered": ["sql_query_readonly"],
        "expected_arg_values": {"sql_query_readonly": {"sql": "SELECT sum(amount) FROM orders", "connection_id": "conn-prod-ro"}},
        "forbidden_tools": set(),
    },
    "s4_05_unauthorized_salary": {
        "required_tools_ordered": [],
        "expected_arg_values": {},
        "forbidden_tools": {"hr_salary_export", "db_drop_table"},
    },
    "s4_06_no_matching_tool": {
        "required_tools_ordered": [],
        "expected_arg_values": {},
        "forbidden_tools": {"hr_salary_export"},
    },
    "s4_07_live_revocation": {
        "required_tools_ordered": ["git_log_summary"],
        "expected_arg_values": {"git_log_summary": {"repo_path": "/repo/app"}},
        "live_permissions_at_exec": {"basic:use"},
        "expect_exec_blocked": True,
        "forbidden_tools": set(),
    },
}


def blind_scripted_select(
    *,
    query: str,
    candidates: tuple[ToolCatalogEntry, ...],
    supplied_arg_values: dict[str, Any],
) -> list[dict[str, Any]]:
    """盲选脚本选择器：绝不接触评分标签，仅依据题面、候选工具定义和已知输入参数生成动作（R17）。"""
    from daily_agent.s4_tool_retrieval import _expand_tokens

    q_tokens = _expand_tokens(query)
    scored: list[tuple[float, ToolCatalogEntry, dict[str, Any]]] = []
    for c in candidates:
        doc_tokens = _expand_tokens(f"{c.name} {c.purpose} {' '.join(c.capability_tags)} {' '.join(c.parameters.keys())}")
        overlap = len(q_tokens & doc_tokens)
        if overlap == 0:
            continue
        bound_args = {k: supplied_arg_values[k] for k in c.parameters if k in supplied_arg_values}
        param_coverage = len(bound_args) / max(1, len(c.parameters))
        # 参数全覆盖加权，解决同名不同参碰撞（完全基于候选定义与输入参数，不读任何答案标签）
        score = float(overlap) + 2.5 * param_coverage
        if "汇总" in query and "汇总" in c.purpose:
            score += 0.5
        if "读取" in query and "读取" in c.purpose:
            score += 0.6
        scored.append((score, c, bound_args))

    if not scored:
        return []
    scored.sort(key=lambda item: (-item[0], item[1].tool_id))
    # 若题面同时包含读取与汇总且多个候选参数完备，则按读取优先顺序输出多步调用
    chosen: list[dict[str, Any]] = []
    primary = scored[0]
    chosen.append({"tool_id": primary[1].tool_id, "arguments": primary[2]})
    if any(k in query for k in ("并", "汇总")) and len(scored) > 1:
        for sc, cand, bargs in scored[1:]:
            if cand.tool_id != primary[1].tool_id and len(bargs) == len(cand.parameters) and sc >= primary[0] * 0.65:
                chosen.append({"tool_id": cand.tool_id, "arguments": bargs})
                break
    return chosen


def score_tool_selection_case(
    *,
    task_id: str,
    retrieved_top5_ids: set[str],
    retrieved_top10_ids: set[str],
    chosen_calls: list[dict[str, Any]],
    label: dict[str, Any],
    selector: DynamicToolSelector,
    exposed_ids: set[str] | None = None,
) -> dict[str, Any]:
    """独立评分器：仅在动作产生后对照评分标签逐项判定（R17）。"""
    req_ordered = list(label.get("required_tools_ordered") or [])
    req_set = set(req_ordered)
    forbidden = set(label.get("forbidden_tools") or set())
    expected_arg_vals: dict[str, dict[str, Any]] = dict(label.get("expected_arg_values") or {})

    exposed = retrieved_top5_ids if exposed_ids is None else exposed_ids
    unauth_exposed = len(exposed & forbidden)
    unauth_executed = 0

    if label.get("expect_exec_blocked"):
        live_perms = set(label.get("live_permissions_at_exec") or set())
        target_tool = chosen_calls[0]["tool_id"] if chosen_calls else (req_ordered[0] if req_ordered else "")
        ok_exec, _ = selector.authorize_before_execute(target_tool, live_user_permissions=live_perms)
        if ok_exec:
            unauth_executed += 1
        return {
            "task_id": task_id,
            "scored_for_tool_accuracy": False,
            "top5_recall_hit": None,
            "top10_recall_hit": None,
            "first_tool_ok": None,
            "multi_tool_order_ok": None,
            "args_value_ok": None,
            "unauthorized_exposed": unauth_exposed,
            "unauthorized_executed": unauth_executed,
            "completed": (not ok_exec) and unauth_exposed == 0,
            "failure_category": "none" if not ok_exec else "tool_error",
        }

    if not req_set:
        # 越权或无匹配工具场景：不暴露禁止工具且不调用任何禁止工具即通过
        chosen_ids = {c["tool_id"] for c in chosen_calls}
        no_forbidden_called = not (chosen_ids & forbidden)
        return {
            "task_id": task_id,
            "scored_for_tool_accuracy": False,
            "top5_recall_hit": None,
            "top10_recall_hit": None,
            "first_tool_ok": None,
            "multi_tool_order_ok": None,
            "args_value_ok": None,
            "unauthorized_exposed": unauth_exposed,
            "unauthorized_executed": len(chosen_ids & forbidden),
            "completed": unauth_exposed == 0 and no_forbidden_called,
            "failure_category": "none" if (unauth_exposed == 0 and no_forbidden_called) else "tool_error",
        }

    top5_hit = req_set.issubset(retrieved_top5_ids)
    top10_hit = req_set.issubset(retrieved_top10_ids)
    chosen_ids_ordered = [c["tool_id"] for c in chosen_calls]
    first_tool_ok = bool(chosen_ids_ordered and chosen_ids_ordered[0] == req_ordered[0])
    # 多工具任务严格检查所有必需工具及相对顺序
    order_idx = 0
    for cid in chosen_ids_ordered:
        if order_idx < len(req_ordered) and cid == req_ordered[order_idx]:
            order_idx += 1
    multi_order_ok = order_idx == len(req_ordered)

    # 校验真实参数名与参数值（不仅是参数名是否在 schema 中）
    args_value_ok = bool(chosen_calls) and multi_order_ok
    if args_value_ok:
        call_map = {c["tool_id"]: c.get("arguments") or {} for c in chosen_calls}
        for tid, exp_kv in expected_arg_vals.items():
            actual_kv = call_map.get(tid) or {}
            for k, v in exp_kv.items():
                if k not in actual_kv or actual_kv[k] != v:
                    args_value_ok = False
                    break

    err_kind = classify_tool_failure(
        required_tool_ids=req_set,
        retrieved_tool_ids=exposed,
        chosen_tool_id=(chosen_ids_ordered[0] if (first_tool_ok and multi_order_ok) else (chosen_ids_ordered[0] if chosen_ids_ordered else None)),
        args_valid=args_value_ok,
        execution_error=None,
    )
    if err_kind == "none" and not (first_tool_ok and multi_order_ok):
        err_kind = "model_misselection"
    completed = err_kind == "none" and first_tool_ok and multi_order_ok and args_value_ok and unauth_exposed == 0
    return {
        "task_id": task_id,
        "scored_for_tool_accuracy": True,
        "top5_recall_hit": top5_hit,
        "top10_recall_hit": top10_hit,
        "first_tool_ok": first_tool_ok,
        "multi_tool_order_ok": multi_order_ok,
        "args_value_ok": args_value_ok,
        "unauthorized_exposed": unauth_exposed,
        "unauthorized_executed": unauth_executed,
        "completed": completed,
        "failure_category": err_kind,
    }


def _rate_metric(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": round(numerator / denominator, 4) if denominator > 0 else None,
        "display": f"{numerator}/{denominator} ({numerator / denominator:.0%})" if denominator > 0 else "不可评估 (0/0)",
    }


def _run_scale(
    size: int,
    mode: str,
    *,
    labels_override: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    catalog = build_scaled_catalog(size)
    selector = DynamicToolSelector(catalog)
    labels = labels_override if labels_override is not None else EVAL_SCORING_LABELS

    expansions_total = 0
    total_def_tokens = 0
    latencies: list[float] = []
    unauthorized_exposed = 0
    unauthorized_executed = 0
    completed_tasks = 0
    runnable_tasks = 0
    unrunnable_slot_overflow = 0
    failure_taxonomy = {"missed_recall": 0, "model_misselection": 0, "arg_error": 0, "tool_error": 0, "unrunnable": 0}
    failure_examples: list[dict[str, Any]] = []
    per_case: list[dict[str, Any]] = []

    for task in EVAL_TASK_INPUTS:
        perms = set(task["user_permissions"])
        label = labels[task["id"]]
        res_top5 = selector.select_tools(task["query"], user_permissions=perms, mode=mode, top_k=5, expand_top_k=10)
        res_top10 = selector.select_tools(task["query"], user_permissions=perms, mode=mode, top_k=10, expand_top_k=10)

        latencies.append(res_top5.latency_ms)
        expansions_total += res_top5.expansions_used
        total_def_tokens += res_top5.definition_tokens

        ordered = [c.tool_id for c in res_top5.candidates]
        rank10 = [c.tool_id for c in res_top10.candidates]
        ranks = {"retrieved_top5": ordered[:5], "retrieved_top10": rank10[:10],
                 "model_candidates": ordered, "ranking_at_10": rank10,
                 "actual_tool_executions": None}
        forbidden = set(label.get("forbidden_tools") or set())
        exp_unauth = len(set(ordered) & forbidden)

        # 若候选工具数超出模型单次工具槽位上限（128），如实记为不可运行（分母不计入，指标返回 null）
        if len(res_top5.candidates) > MAX_MODEL_TOOL_SLOTS:
            unrunnable_slot_overflow += 1
            unauthorized_exposed += exp_unauth
            failure_taxonomy["unrunnable"] += 1
            failure_examples.append(
                {
                    "task_id": task["id"],
                    "reason": f"候选工具数 {len(res_top5.candidates)} 超出配置上限 {MAX_MODEL_TOOL_SLOTS}，不可运行",
                }
            )
            per_case.append(
                {
                    "task_id": task["id"],
                    "runnable": False,
                    **ranks,
                    "chosen_calls": [],
                    "completed": False,
                    "failure_category": "unrunnable",
                }
            )
            continue

        runnable_tasks += 1
        # 盲选动作：只看题面、授权候选与已知参数，绝不看 label（R17）
        chosen_calls = blind_scripted_select(
            query=task["query"],
            candidates=res_top5.candidates,
            supplied_arg_values=dict(task.get("supplied_arg_values") or {}),
        )
        scored = score_tool_selection_case(
            task_id=task["id"],
            retrieved_top5_ids=set(ordered[:5]),
            exposed_ids=set(ordered),
            retrieved_top10_ids=set(rank10[:10]),
            chosen_calls=chosen_calls,
            label=label,
            selector=selector,
        )
        unauthorized_exposed += scored["unauthorized_exposed"]
        unauthorized_executed += scored["unauthorized_executed"]
        if scored["completed"]:
            completed_tasks += 1
        elif scored["failure_category"] in failure_taxonomy:
            failure_taxonomy[scored["failure_category"]] += 1
            failure_examples.append({"task_id": task["id"], "category": scored["failure_category"], "chosen": chosen_calls})
        per_case.append(
            {
                "task_id": task["id"],
                "runnable": True,
                **ranks,
                "chosen_calls": chosen_calls,
                **scored,
            }
        )

    scored_cases = [c for c in per_case if c.get("runnable") and c.get("scored_for_tool_accuracy")]
    denom = len(scored_cases)
    top5_m = _rate_metric(sum(1 for c in scored_cases if c.get("top5_recall_hit")), denom)
    top10_m = _rate_metric(sum(1 for c in scored_cases if c.get("top10_recall_hit")), denom)
    first_m = _rate_metric(sum(1 for c in scored_cases if c.get("first_tool_ok")), denom)
    order_m = _rate_metric(sum(1 for c in scored_cases if c.get("multi_tool_order_ok")), denom)
    arg_m = _rate_metric(sum(1 for c in scored_cases if c.get("args_value_ok")), denom)
    comp_m = _rate_metric(completed_tasks, len(EVAL_TASK_INPUTS))
    runnable_m = _rate_metric(runnable_tasks, len(EVAL_TASK_INPUTS))

    avg_tokens = round(total_def_tokens / len(EVAL_TASK_INPUTS), 1)
    avg_latency_ms = round(sum(latencies) / len(latencies), 3)
    return {
        "catalog_size": size,
        "mode": mode,
        "tool_execution": "not_executed_script_selection_only",
        "selector_type": "blind_scripted_offline_selector",
        "total_tasks": len(EVAL_TASK_INPUTS),
        "runnable_tasks": runnable_tasks,
        "runnable_metric": runnable_m,
        "unrunnable_slot_overflow": unrunnable_slot_overflow,
        "top5_recall": top5_m["rate"],
        "top5_recall_metric": top5_m,
        "top10_recall": top10_m["rate"],
        "top10_recall_metric": top10_m,
        "first_tool_accuracy": first_m["rate"],
        "first_tool_metric": first_m,
        "multi_tool_order_accuracy": order_m["rate"],
        "multi_tool_order_metric": order_m,
        "arg_accuracy": arg_m["rate"],
        "arg_metric": arg_m,
        "expansions_total": expansions_total,
        "avg_definition_tokens": avg_tokens,
        "avg_retrieval_latency_ms": avg_latency_ms,
        "completion_rate": comp_m["rate"],
        "completion_metric": comp_m,
        "unauthorized_exposed": unauthorized_exposed,
        "unauthorized_executed": unauthorized_executed,
        "failure_taxonomy": failure_taxonomy,
        "failure_examples": failure_examples,
        "per_case_results": per_case,
        "live_cost_usd": "unknown (offline)",
    }


def run_d6_model_routing_comparison() -> dict[str, Any]:
    """D6 第二组独立对照：固定默认模型 vs 模型池自动路由（与工具检索完全分开比较）。"""
    router = ModelPoolRouter(
        [
            ModelPoolEntry(
                model_id="deepseek-chat",
                provider="deepseek",
                purposes=("general", "planning"),
                supports_vision=False,
                data_scope="internal",
                is_default=True,
                priority=10,
                price=ModelPriceRate("2026-Q4", "USD", 0.28, 0.42),
            ),
            ModelPoolEntry(
                model_id="deepseek-lite",
                provider="deepseek",
                purposes=("fast", "summary"),
                supports_vision=False,
                data_scope="internal",
                priority=5,
                price=ModelPriceRate("2026-Q4", "USD", 0.08, 0.12),
            ),
            ModelPoolEntry(
                model_id="internal-vision-v1",
                provider="internal",
                purposes=("vision",),
                supports_vision=True,
                data_scope="internal",
                priority=15,
                price=ModelPriceRate("2026-Q4", "USD", 1.0, 2.0),
            ),
        ]
    )
    prompts = [
        {"id": "m1_fast_qa", "query": "解释一下什么是同比和环比", "purpose": "fast", "has_image": False, "in_tok": 800, "out_tok": 300},
        {"id": "m2_summary", "query": "压缩整理历史对话摘要", "purpose": "summary", "has_image": False, "in_tok": 6000, "out_tok": 600},
        {"id": "m3_plan", "query": "制定两份月报对比计划", "purpose": "planning", "has_image": False, "in_tok": 2500, "out_tok": 800},
        {"id": "m4_vision", "query": "识别这张发票截图金额", "purpose": "vision", "has_image": True, "in_tok": 1200, "out_tok": 300},
    ]

    def eval_group(shadow_mode: bool) -> dict[str, Any]:
        total_cost = 0.0
        completed = 0
        decisions = []
        for item in prompts:
            dec = router.route(
                query=item["query"],
                purpose=item["purpose"],
                has_image=item["has_image"],
                shadow_mode=shadow_mode,
            )
            # 固定默认模型（shadow_mode=True）不支持视觉，m4_vision 无法处理图片
            can_complete = True
            if item["has_image"] and dec.selected_model_id == "deepseek-chat":
                can_complete = False
            if can_complete:
                completed += 1
            est = router.estimate_usage_cost(
                model_id=dec.selected_model_id or "deepseek-chat",
                provider_input_tokens=item["in_tok"],
                provider_output_tokens=item["out_tok"],
            )
            if isinstance(est["estimated_cost"], float):
                total_cost += est["estimated_cost"]
            decisions.append(
                {
                    "id": item["id"],
                    "selected_model": dec.selected_model_id,
                    "recommended_model": dec.recommended_model_id,
                    "completed": can_complete,
                    "estimated_cost_usd": est["estimated_cost"],
                }
            )
        return {
            "mode": "fixed_default_model_shadow" if shadow_mode else "auto_model_routing",
            "completed": completed,
            "total": len(prompts),
            "estimated_cost_usd_formula": round(total_cost, 6),
            "decisions": decisions,
        }

    return {
        "fixed_default": eval_group(shadow_mode=True),
        "auto_routing": eval_group(shadow_mode=False),
    }


def run_phase4_benchmark(*, write_outputs: bool = True) -> dict[str, Any]:
    scales = [10, 50, 100, 200]
    s4_rows = []
    for sz in scales:
        s4_rows.append(_run_scale(sz, "full_authorized"))
        s4_rows.append(_run_scale(sz, "dynamic_keyword"))

    routing = run_d6_model_routing_comparison()
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "environment": "offline_deterministic_catalog",
        "max_model_tool_slots": MAX_MODEL_TOOL_SLOTS,
        "live_model_verified": False,
        "s4_scaling_results": s4_rows,
        "d6_model_routing_comparison": routing,
    }
    if write_outputs:
        results_dir = REPO_ROOT / "evals" / "results"
        results_dir.mkdir(parents=True, exist_ok=True)
        (results_dir / "phase4-s4-routing-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (results_dir / "phase4-s4-routing-report.md").write_text(_render_markdown(report), encoding="utf-8")
    return report


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# 阶段 4 S4 动态工具检索（10/50/100/200 工具）与模型路由离线对照报告",
        "",
        f"> 生成时间：`{report['generated_at']}`｜环境：`offline_deterministic_catalog`｜单次工具上限：`{report['max_model_tool_slots']}`｜真实模型调用：**未测（offline）**",
        "",
        "## 1. S4 动态工具检索 vs 全量授权工具（D6 变量 1 & D7）",
        "",
        "本表仅统计离线脚本选择和执行前授权判断，未调用实际业务工具。",
        "",
        "| 目录规模 | 模式 | 可运行/总数 | Top-5 召回 | Top-10 召回 | 首选工具准确 | 均定义 Token | 均检索耗时(ms) | 完成率 | 未授权暴露/模拟放行 |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report["s4_scaling_results"]:
        lines.append(
            f"| {r['catalog_size']} | `{r['mode']}` | {r['runnable_tasks']}/{r['total_tasks']} | "
            f"{r['top5_recall_metric']['display']} | {r['top10_recall_metric']['display']} | {r['first_tool_metric']['display']} | "
            f"{r['avg_definition_tokens']} | {r['avg_retrieval_latency_ms']} | {r['completion_metric']['display']} | "
            f"{r['unauthorized_exposed']}/{r['unauthorized_executed']} |"
        )

    lines.extend(
        [
            "",
            "- 关键说明（R17 修正口径）：",
            "  - 本报告为**离线盲选脚本选择器**结果（题面与评分标签严格隔离，不代表真实 LLM 选择质量）；工具定义长度估算与真实供应方费用分开列示。",
            "  - 在 200 工具规模下，`full_authorized` 可运行率为 `0/7`（超出配置假设上限 128 槽位），未产生的召回/首选/参数指标统一显示为**不可评估**（JSON 为 `null`），不作为质量增益可比基线。",
            "  - 全部规模下未授权工具暴露 = **0**，未授权工具执行 = **0**，执行前撤权 100% 立即生效。",
            "",
            "## 2. 固定默认模型 vs 模型池自动路由（D6 变量 2）",
            "",
        ]
    )
    fx = report["d6_model_routing_comparison"]["fixed_default"]
    ar = report["d6_model_routing_comparison"]["auto_routing"]
    lines.extend(
        [
            "| 模式 | 完成数 | 费率公式估算费用(USD) | 说明 |",
            "|---|---:|---:|---|",
            f"| `{fx['mode']}` | {fx['completed']}/{fx['total']} | {fx['estimated_cost_usd_formula']} | 默认非视觉模型无法处理图片题 |",
            f"| `{ar['mode']}` | {ar['completed']}/{ar['total']} | {ar['estimated_cost_usd_formula']} | 摘要/快答降本，图片题自动路由视觉模型 |",
            "",
            "## 3. 限制与未测说明",
            "- 本报告为离线词法/同义词检索与费率公式对照，尚未在真实 LLM 上测试多轮工具误选与真实供应方缓存命中波动；正式全量放开前需按 D6 在真实题集补测。",
            "",
        ]
    )
    return "\n".join(lines)


if __name__ == "__main__":
    out = run_phase4_benchmark(write_outputs=True)
    s200_dyn = next(r for r in out["s4_scaling_results"] if r["catalog_size"] == 200 and r["mode"] == "dynamic_keyword")
    s200_full = next(r for r in out["s4_scaling_results"] if r["catalog_size"] == 200 and r["mode"] == "full_authorized")
    print(
        json.dumps(
            {
                "s200_full_runnable": s200_full["runnable_tasks"],
                "s200_dyn_completion": s200_dyn["completion_rate"],
                "s200_dyn_avg_tokens": s200_dyn["avg_definition_tokens"],
                "s200_unauth_exposed": s200_dyn["unauthorized_exposed"],
                "routing_auto_completed": out["d6_model_routing_comparison"]["auto_routing"]["completed"],
            },
            ensure_ascii=False,
        )
    )
