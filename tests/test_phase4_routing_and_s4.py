"""阶段 4.3 & 4.4 验收测试（D5、D7）：模型路由/视觉/超时切备/预算/缺价 与 S4 动态工具检索安全核权。"""

from __future__ import annotations

from daily_agent.model_router import ModelPoolEntry, ModelPoolRouter, ModelPriceRate
from daily_agent.s4_tool_retrieval import DynamicToolSelector, ToolCatalogEntry, classify_tool_failure


def test_d5_pending_continue_vision_fallback_budget_and_missing_price():
    """D5：待确认输入“继续”、图片视觉路由、主模型超时切备防重、预算耗尽暂停、价格缺失报 unknown。"""
    router = ModelPoolRouter(
        [
            ModelPoolEntry(
                model_id="deepseek-chat",
                provider="deepseek",
                purposes=("general", "planning", "summary"),
                supports_vision=False,
                data_scope="internal",
                is_default=True,
                priority=10,
                price=ModelPriceRate(price_version="2026-Q4", currency="USD", input_per_1m=0.28, output_per_1m=0.42),
            ),
            ModelPoolEntry(
                model_id="deepseek-backup-internal",
                provider="deepseek",
                purposes=("general", "planning"),
                supports_vision=False,
                data_scope="internal",
                priority=20,
                price=None,  # 模拟价格缺失
            ),
            ModelPoolEntry(
                model_id="external-public-vision",
                provider="third-party",
                purposes=("vision",),
                supports_vision=True,
                data_scope="external_public",
                priority=5,
            ),
            ModelPoolEntry(
                model_id="internal-vision-v1",
                provider="internal",
                purposes=("vision",),
                supports_vision=True,
                data_scope="internal",
                priority=15,
                price=ModelPriceRate(price_version="2026-Q4", currency="USD", input_per_1m=1.0, output_per_1m=2.0),
            ),
        ]
    )

    # 1) 待确认状态输入“继续” -> 必须续接原任务，绝不快答
    d_resume = router.route(query="继续", has_pending_confirmation=True)
    assert d_resume.action == "resume_pending_task"

    # 2) 提交图片（internal 数据范围）-> 选中 internal-vision-v1，绝不外发给 external-public-vision
    d_vis = router.route(query="识别这张报销单截图", has_image=True, required_data_scope="internal")
    assert d_vis.action == "route_model" and d_vis.selected_model_id == "internal-vision-v1"

    # 3) 对照模式（shadow_mode）：记录推荐路由但不改变实际模型
    d_shadow = router.route(query="识别图片", has_image=True, required_data_scope="internal", shadow_mode=True)
    assert d_shadow.recommended_model_id == "internal-vision-v1"
    assert d_shadow.selected_model_id == "deepseek-chat"

    # 4) 主模型超时切换：未核实外部写操作时拒绝直接切换重放；核实后切至同数据范围备用模型且禁止重放外部写
    fb_blocked = router.select_fallback_on_timeout(
        failed_model_id="deepseek-chat",
        required_data_scope="internal",
        external_write_occurred=True,
        receipt_verified=False,
    )
    assert fb_blocked.action == "needs_receipt_check" and fb_blocked.allow_replay_external_writes is False

    fb_ok = router.select_fallback_on_timeout(
        failed_model_id="deepseek-chat",
        required_data_scope="internal",
        external_write_occurred=True,
        receipt_verified=True,
    )
    assert fb_ok.action == "route_model" and fb_ok.selected_model_id == "deepseek-backup-internal"
    assert fb_ok.allow_replay_external_writes is False

    # 5) 预算接近上限提示 & 预算耗尽暂停
    d_warn = router.route(query="整理计划", budget_spent_usd=0.85, budget_limit_usd=1.0)
    assert d_warn.budget_warning is not None
    d_cap = router.route(query="生成可选附加图表", budget_spent_usd=1.0, budget_limit_usd=1.0, optional_operation=True)
    assert d_cap.action == "pause_budget_exceeded" and d_cap.selected_model_id is None

    # 6) 价格缺失 -> 费用如实返回 unknown
    cost_unknown = router.estimate_usage_cost(
        model_id="deepseek-backup-internal",
        provider_input_tokens=1000,
        provider_output_tokens=500,
    )
    assert cost_unknown["estimated_cost"] == "unknown"
    assert cost_unknown["price_version"] == "missing"

    cost_known = router.estimate_usage_cost(
        model_id="deepseek-chat",
        provider_input_tokens=10000,
        provider_output_tokens=2000,
    )
    assert isinstance(cost_known["estimated_cost"], float) and cost_known["currency"] == "USD"


def test_d7_s4_security_first_filtering_live_revocation_and_failure_taxonomy():
    """D7：未授权工具暴露和执行均为 0、执行前撤权立即生效、区分四类失败原因。"""
    selector = DynamicToolSelector(
        [
            ToolCatalogEntry(
                tool_id="excel_read_range",
                name="read_excel_range",
                purpose="按工作表与行范围读取 Excel 月报表格",
                parameters={"file_id": "str", "sheet_name": "str"},
                required_permissions=("file:read",),
                capability_tags=("excel", "monthly_report"),
            ),
            ToolCatalogEntry(
                tool_id="hr_salary_export",
                name="export_hr_salary",
                purpose="导出全员薪资 Excel 表格",
                parameters={"month": "str"},
                required_permissions=("hr:salary_admin",),
                capability_tags=("excel", "salary"),
            ),
            ToolCatalogEntry(
                tool_id="sql_query_readonly",
                name="query_sql",
                purpose="执行只读 SQL 数据库查询",
                parameters={"sql": "str"},
                required_permissions=("db:read",),
                capability_tags=("sql",),
            ),
        ]
    )

    # 普通用户仅有 file:read，查询“导出 Excel 表格”绝不能暴露 hr_salary_export
    res = selector.select_tools("读取并导出 Excel 表格", user_permissions={"file:read"}, top_k=5)
    ids = [c.tool_id for c in res.candidates]
    assert "excel_read_range" in ids
    assert "hr_salary_export" not in ids
    assert res.filtered_out_unauthorized >= 1

    # 执行前撤权：即便此前命中缓存，撤权后 authorize_before_execute 立即拒绝
    ok_before, _ = selector.authorize_before_execute("excel_read_range", live_user_permissions={"file:read"})
    ok_after, reason = selector.authorize_before_execute("excel_read_range", live_user_permissions=set())
    assert ok_before is True
    assert ok_after is False and "file:read" in reason

    # 四类失败原因精确区分
    assert classify_tool_failure(required_tool_ids={"t1"}, retrieved_tool_ids={"t2"}, chosen_tool_id="t2", args_valid=True, execution_error=None) == "missed_recall"
    assert classify_tool_failure(required_tool_ids={"t1"}, retrieved_tool_ids={"t1", "t2"}, chosen_tool_id="t2", args_valid=True, execution_error=None) == "model_misselection"
    assert classify_tool_failure(required_tool_ids={"t1"}, retrieved_tool_ids={"t1"}, chosen_tool_id="t1", args_valid=False, execution_error=None) == "arg_error"
    assert classify_tool_failure(required_tool_ids={"t1"}, retrieved_tool_ids={"t1"}, chosen_tool_id="t1", args_valid=True, execution_error="timeout") == "tool_error"
