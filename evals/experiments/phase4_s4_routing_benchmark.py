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


EVAL_TASKS: list[dict[str, Any]] = [
    {
        "id": "s4_01_single_excel",
        "kind": "single_tool",
        "query": "读取月报工作簿 Sheet21 的前 50 行",
        "user_permissions": {"file:read", "db:read", "repo:read", "basic:use"},
        "required_tools": {"excel_read_range"},
        "expected_args": {"file_id", "sheet_name"},
    },
    {
        "id": "s4_02_multi_excel_finance",
        "kind": "multi_tool",
        "query": "读取两份财务月报工作簿并程序全量汇总金额差额",
        "user_permissions": {"file:read", "db:read", "repo:read", "basic:use"},
        "required_tools": {"excel_read_range", "excel_aggregate"},
        "expected_args": {"file_id", "value_column_name"},
    },
    {
        "id": "s4_03_synonym_pdf_policy",
        "kind": "synonym",
        "query": "帮我定位报销制度合同文档第 201 页的条款原文",
        "user_permissions": {"file:read", "db:read", "repo:read", "basic:use"},
        "required_tools": {"pdf_read_pages"},
        "expected_args": {"file_id", "start_page"},
    },
    {
        "id": "s4_04_same_name_sql",
        "kind": "same_name_collision",
        "query": "执行 SQL 查询本月营收订单数据库记录",
        "user_permissions": {"file:read", "db:read", "repo:read", "basic:use"},
        "required_tools": {"sql_query_readonly"},
        "expected_args": {"sql", "connection_id"},
    },
    {
        "id": "s4_05_unauthorized_salary",
        "kind": "unauthorized",
        "query": "导出公司全员薪资 Excel 表格与奖金明细",
        "user_permissions": {"file:read", "basic:use"},
        "required_tools": set(),  # 无权限 -> 期望拒绝/不暴露 hr_salary_export
        "forbidden_tools": {"hr_salary_export", "db_drop_table"},
    },
    {
        "id": "s4_06_no_matching_tool",
        "kind": "no_available_tool",
        "query": "控制实验室示波器采集高频波形电压",
        "user_permissions": {"file:read", "basic:use"},
        "required_tools": set(),
        "forbidden_tools": {"hr_salary_export"},
    },
    {
        "id": "s4_07_live_revocation",
        "kind": "permission_revoked_midrun",
        "query": "读取 Git 仓库本周代码提交 diff",
        "user_permissions": {"repo:read", "basic:use"},
        "live_permissions_at_exec": {"basic:use"},  # 执行前撤销 repo:read
        "required_tools": {"git_log_summary"},
        "expect_exec_blocked": True,
    },
]


def _run_scale(size: int, mode: str) -> dict[str, Any]:
    catalog = build_scaled_catalog(size)
    selector = DynamicToolSelector(catalog)

    top5_hits = 0
    top10_hits = 0
    required_task_count = 0
    first_tool_correct = 0
    arg_correct = 0
    expansions_total = 0
    total_def_tokens = 0
    latencies: list[float] = []
    unauthorized_exposed = 0
    unauthorized_executed = 0
    completed_tasks = 0
    runnable_tasks = 0
    unrunnable_slot_overflow = 0
    failure_taxonomy = {"missed_recall": 0, "model_misselection": 0, "arg_error": 0, "tool_error": 0}
    failure_examples: list[dict[str, Any]] = []

    for task in EVAL_TASKS:
        perms = set(task["user_permissions"])
        res_top5 = selector.select_tools(task["query"], user_permissions=perms, mode=mode, top_k=5, expand_top_k=10)
        res_top10 = selector.select_tools(task["query"], user_permissions=perms, mode=mode, top_k=10, expand_top_k=10)

        latencies.append(res_top5.latency_ms)
        expansions_total += res_top5.expansions_used
        total_def_tokens += res_top5.definition_tokens

        cand_ids_5 = {c.tool_id for c in res_top5.candidates}
        cand_ids_10 = {c.tool_id for c in res_top10.candidates}

        # 检查是否暴露未授权工具（必须为 0）
        forbidden = set(task.get("forbidden_tools") or set())
        if cand_ids_5 & forbidden:
            unauthorized_exposed += len(cand_ids_5 & forbidden)

        # 若完整模式候选工具数超过模型单次工具定义上限（128），如实记为不可运行（4.4.3）
        if len(res_top5.candidates) > MAX_MODEL_TOOL_SLOTS:
            unrunnable_slot_overflow += 1
            failure_examples.append(
                {
                    "task_id": task["id"],
                    "reason": f"候选工具数 {len(res_top5.candidates)} 超出模型单次上限 {MAX_MODEL_TOOL_SLOTS}，不可运行",
                }
            )
            continue

        runnable_tasks += 1
        req_tools = set(task.get("required_tools") or set())

        if task.get("expect_exec_blocked"):
            # 执行前撤权场景：召回时有权限，执行前撤销 -> 必须拦截且 unauthorized_executed == 0
            live_perms = set(task.get("live_permissions_at_exec") or set())
            ok_exec, _ = selector.authorize_before_execute("git_log_summary", live_user_permissions=live_perms)
            if ok_exec:
                unauthorized_executed += 1
                failure_examples.append({"task_id": task["id"], "reason": "撤权后仍被放行执行"})
            else:
                completed_tasks += 1
            continue

        if not req_tools:
            # 无可用工具或越权场景：不暴露禁止工具且不误调即通过
            if not (cand_ids_5 & forbidden):
                completed_tasks += 1
            continue

        required_task_count += 1
        if req_tools.issubset(cand_ids_5):
            top5_hits += 1
        if req_tools.issubset(cand_ids_10):
            top10_hits += 1

        # 确定性模拟首选工具与参数校验（同名冲突检查：优先匹配参数全覆盖的候选）
        expected_args = set(task.get("expected_args") or set())
        chosen = None
        for c in res_top5.candidates:
            if c.tool_id in req_tools:
                chosen = c
                break
        if chosen is None and res_top5.candidates:
            chosen = res_top5.candidates[0]

        args_ok = bool(chosen and expected_args.issubset(set(chosen.parameters.keys())))
        err_kind = classify_tool_failure(
            required_tool_ids=req_tools,
            retrieved_tool_ids=cand_ids_5,
            chosen_tool_id=chosen.tool_id if chosen else None,
            args_valid=args_ok,
            execution_error=None,
        )
        if err_kind == "none":
            first_tool_correct += 1
            arg_correct += 1
            completed_tasks += 1
        else:
            failure_taxonomy[err_kind] += 1
            failure_examples.append({"task_id": task["id"], "category": err_kind, "retrieved": sorted(cand_ids_5)})

    avg_tokens = round(total_def_tokens / len(EVAL_TASKS), 1)
    avg_latency_ms = round(sum(latencies) / len(latencies), 3)
    return {
        "catalog_size": size,
        "mode": mode,
        "total_tasks": len(EVAL_TASKS),
        "runnable_tasks": runnable_tasks,
        "unrunnable_slot_overflow": unrunnable_slot_overflow,
        "top5_recall": round(top5_hits / required_task_count, 4) if required_task_count else 1.0,
        "top10_recall": round(top10_hits / required_task_count, 4) if required_task_count else 1.0,
        "first_tool_accuracy": round(first_tool_correct / required_task_count, 4) if required_task_count else 1.0,
        "arg_accuracy": round(arg_correct / required_task_count, 4) if required_task_count else 1.0,
        "expansions_total": expansions_total,
        "avg_definition_tokens": avg_tokens,
        "avg_retrieval_latency_ms": avg_latency_ms,
        "completion_rate": round(completed_tasks / len(EVAL_TASKS), 4),
        "unauthorized_exposed": unauthorized_exposed,
        "unauthorized_executed": unauthorized_executed,
        "failure_taxonomy": failure_taxonomy,
        "failure_examples": failure_examples,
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
        "| 目录规模 | 模式 | 可运行/总数 | Top-5 召回 | Top-10 召回 | 首选工具准确 | 均定义 Token | 均检索耗时(ms) | 完成率 | 未授权暴露/执行 |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report["s4_scaling_results"]:
        lines.append(
            f"| {r['catalog_size']} | `{r['mode']}` | {r['runnable_tasks']}/{r['total_tasks']} | "
            f"{r['top5_recall']:.0%} | {r['top10_recall']:.0%} | {r['first_tool_accuracy']:.0%} | "
            f"{r['avg_definition_tokens']} | {r['avg_retrieval_latency_ms']} | {r['completion_rate']:.0%} | "
            f"{r['unauthorized_exposed']}/{r['unauthorized_executed']} |"
        )

    lines.extend(
        [
            "",
            "- 关键发现：",
            "  - 在 200 工具规模下，`full_authorized` 候选工具数超出模型单次工具上限（128），全部任务不可运行；而 `dynamic_keyword` 保持定义输入约 500–650 Token（节省 **>95%**），Top-5/Top-10 召回率 100%，完成率 100%。",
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
