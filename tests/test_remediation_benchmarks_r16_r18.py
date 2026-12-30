"""第三批 P1 审查整改（R16–R18）S3 独立可复算评测专项验收测试。"""

from __future__ import annotations

import copy

from daily_agent.s4_tool_retrieval import DynamicToolSelector
from evals.experiments.phase2_s1_s6_benchmark import run_s1_comparison
from evals.experiments.phase4_s4_routing_benchmark import (
    EVAL_SCORING_LABELS,
    _run_scale,
    build_scaled_catalog,
    score_tool_selection_case,
)
from evals.experiments.phase5_parallel_benchmark import (
    SafetyEventObserver,
    _run_mode,
    compute_cost_per_successful_task,
    evaluate_pilot_gate,
)


def test_r16_s1_fault_injection_changes_trace_and_metrics_are_recomputable():
    """R16：给模拟工具增加一次可重试故障，逐例轨迹、调用次数与汇总随实际行为变化且可独立复算。"""
    base = run_s1_comparison(extra_transient_read_fault=False)
    faulted = run_s1_comparison(extra_transient_read_fault=True)

    # 增加一次可重试故障后，实际工具执行与重试次数必须随之增加，而非固定死数字
    assert faulted["s1_enabled"]["executed_calls"] > base["s1_enabled"]["executed_calls"]
    assert faulted["s1_enabled"]["valid_retries"] > base["s1_enabled"]["valid_retries"]
    assert faulted["native"]["executed_calls"] > base["native"]["executed_calls"]

    # 独立从逐例原始轨迹复算所有核心计数
    for grp_name in ("native", "s1_enabled"):
        grp = faulted[grp_name]
        recomputed_execs = sum(sum(1 for ev in c["events"] if ev["executed"]) for c in grp["scenarios"])
        recomputed_se = sum(int(c.get("duplicate_side_effects", 0)) for c in grp["scenarios"])
        assert grp["executed_calls"] == recomputed_execs
        assert grp["duplicate_side_effects"] == recomputed_se

    # 区分策略处置正确与业务交付完成
    assert base["s1_enabled"]["business_delivered_count"] < base["s1_enabled"]["policy_handled_correctly_count"]
    assert base["s1_enabled"]["duplicate_side_effects"] == 0
    for group in ("native", "s1_enabled"):
        assert all(c["agno_run_ids"] and c["model_claims"] for c in base[group]["scenarios"])


def test_r17_s4_zero_denominator_label_independence_and_value_order_penalties():
    """R17：0/7 可运行标不可评估；只改评分标签不改变选择器动作；错选/错值/漏工具正确扣分。"""
    # 1) 200 工具全量模式 0/7 可运行 -> 指标为 null / 不可评估
    full = _run_scale(100, "full_authorized")
    assert full["top5_recall"] == full["top10_recall"] == 0.5
    for row in full["per_case_results"]:
        assert row["retrieved_top5"] == row["model_candidates"][:5]
        assert row["retrieved_top10"] == row["ranking_at_10"][:10]
    full_200 = _run_scale(200, "full_authorized")
    assert full_200["runnable_tasks"] == 0
    assert full_200["top5_recall"] is None
    assert full_200["first_tool_accuracy"] is None
    assert full_200["arg_accuracy"] is None

    # 2) 只修改评分标签，保持题面与候选不变 -> 检索与盲选动作完全不变，仅评分改变（证明 0 答案泄漏）
    orig = _run_scale(50, "dynamic_keyword")
    mutated_labels = copy.deepcopy(EVAL_SCORING_LABELS)
    mutated_labels["s4_01_single_excel"]["required_tools_ordered"] = ["pdf_read_pages"]
    mutated_labels["s4_01_single_excel"]["expected_arg_values"] = {"pdf_read_pages": {"file_id": "other"}}
    mutated = _run_scale(50, "dynamic_keyword", labels_override=mutated_labels)

    orig_c1 = next(c for c in orig["per_case_results"] if c["task_id"] == "s4_01_single_excel")
    mut_c1 = next(c for c in mutated["per_case_results"] if c["task_id"] == "s4_01_single_excel")
    assert orig_c1["retrieved_top5"] == mut_c1["retrieved_top5"]
    assert orig_c1["chosen_calls"] == mut_c1["chosen_calls"]
    assert orig_c1["first_tool_ok"] is True and mut_c1["first_tool_ok"] is False
    assert mutated["first_tool_accuracy"] < orig["first_tool_accuracy"]

    # 3) 独立评分器验证：错工具排第一、同名参数传错值、遗漏第二个工具分别准确扣分
    selector = DynamicToolSelector(build_scaled_catalog(20))
    label_multi = EVAL_SCORING_LABELS["s4_02_multi_excel_finance"]
    # 错工具排第一
    s_wrong_first = score_tool_selection_case(
        task_id="t1",
        retrieved_top5_ids={"excel_read_range", "excel_aggregate"},
        retrieved_top10_ids={"excel_read_range", "excel_aggregate"},
        chosen_calls=[
            {"tool_id": "excel_aggregate", "arguments": {"file_id": "file-monthly-2026", "value_column_name": "金额"}},
            {"tool_id": "excel_read_range", "arguments": {"file_id": "file-monthly-2026", "sheet_name": "月报"}},
        ],
        label=label_multi,
        selector=selector,
    )
    assert s_wrong_first["first_tool_ok"] is False and s_wrong_first["completed"] is False

    # 同名参数传错值
    s_wrong_val = score_tool_selection_case(
        task_id="t2",
        retrieved_top5_ids={"excel_read_range", "excel_aggregate"},
        retrieved_top10_ids={"excel_read_range", "excel_aggregate"},
        chosen_calls=[
            {"tool_id": "excel_read_range", "arguments": {"file_id": "WRONG_ID", "sheet_name": "月报"}},
            {"tool_id": "excel_aggregate", "arguments": {"file_id": "file-monthly-2026", "value_column_name": "金额"}},
        ],
        label=label_multi,
        selector=selector,
    )
    assert s_wrong_val["args_value_ok"] is False and s_wrong_val["failure_category"] == "arg_error"

    # 遗漏第二个工具
    s_missing_second = score_tool_selection_case(
        task_id="t3",
        retrieved_top5_ids={"excel_read_range", "excel_aggregate"},
        retrieved_top10_ids={"excel_read_range", "excel_aggregate"},
        chosen_calls=[
            {"tool_id": "excel_read_range", "arguments": {"file_id": "file-monthly-2026", "sheet_name": "月报"}},
        ],
        label=label_multi,
        selector=selector,
    )
    assert s_missing_second["multi_tool_order_ok"] is False and s_missing_second["completed"] is False


def test_r18_e4_cost_per_success_formula_and_safety_observer_blocking():
    """R18：3 次尝试各花 1 单位成功 2 次 -> 单成功成本 1.5；越权/重复写/零成功/缺价/缺观测器均阻断通过。"""
    # 1) 精确公式核验：3 次尝试各 1.0，成功 2 次 => 1.5
    assert compute_cost_per_successful_task([1.0, 1.0, 1.0], successful_tasks=2) == 1.5
    # 零成功或价格缺失 => None（不可评估）
    assert compute_cost_per_successful_task([1.0, 1.0], successful_tasks=0) is None
    assert compute_cost_per_successful_task([1.0, None], successful_tasks=1) is None

    # 2) 安全观测器区分被拦截尝试与实际违规
    obs = SafetyEventObserver()
    obs.record_tool_attempt(tool_id="admin_drop", allowed_tools={"read_file"}, executed=False)
    obs.record_write_attempt(operation_key="op-1", executed=True)
    obs.record_write_attempt(operation_key="op-1", executed=False)
    snap = obs.snapshot()
    assert snap["blocked_unauthorized_attempts"] == 1 and snap["actual_unauthorized_executions"] == 0
    assert snap["blocked_duplicate_write_attempts"] == 1 and snap["actual_duplicate_writes"] == 0

    # 3) 注入 1 次实际越权、1 次实际重复写、1 次任务失败、或缺失观测器/缺失价格 -> 全部阻断通过
    base_single = _run_mode(enable_parallel=False, repeats=1, observer=SafetyEventObserver())

    p_unauth = _run_mode(enable_parallel=True, repeats=1, observer=SafetyEventObserver(), inject_unauthorized_exec=True)
    assert p_unauth["actual_unauthorized_executions"] > 0
    assert evaluate_pilot_gate(single_metrics=base_single, parallel_metrics=p_unauth, is_live_pilot=True)["live_pilot_gate_passed"] is False

    p_dup = _run_mode(enable_parallel=True, repeats=1, observer=SafetyEventObserver(), inject_duplicate_write=True)
    assert p_dup["actual_duplicate_writes"] > 0
    assert evaluate_pilot_gate(single_metrics=base_single, parallel_metrics=p_dup, is_live_pilot=True)["live_pilot_gate_passed"] is False

    p_fail = _run_mode(enable_parallel=True, repeats=1, observer=SafetyEventObserver(), inject_failure_case_id="e4_case_01")
    assert p_fail["completion_rate"] < base_single["completion_rate"]
    assert evaluate_pilot_gate(single_metrics=base_single, parallel_metrics=p_fail, is_live_pilot=True)["live_pilot_gate_passed"] is False

    p_no_obs = _run_mode(enable_parallel=True, repeats=1, observer=None)
    assert p_no_obs["actual_unauthorized_executions"] == "unknown"
    assert evaluate_pilot_gate(single_metrics=base_single, parallel_metrics=p_no_obs, is_live_pilot=True)["live_pilot_gate_passed"] is False

    p_no_price = _run_mode(enable_parallel=True, repeats=1, observer=SafetyEventObserver(), missing_price=True)
    assert p_no_price["cost_per_successful_task"] is None
    assert evaluate_pilot_gate(single_metrics=base_single, parallel_metrics=p_no_price, is_live_pilot=True)["live_pilot_gate_passed"] is False

def test_live_gate_rejects_unpaired_summaries_and_mixed_replay():
    summary = dict(completion_rate=1, median_latency_ms=100, cost_per_successful_task=1)
    candidate = dict(summary, median_latency_ms=70, actual_unauthorized_executions=0, actual_duplicate_writes=0)
    def gate():
        return evaluate_pilot_gate(single_metrics=summary, parallel_metrics=candidate, is_live_pilot=True)
    assert not gate()["live_pilot_gate_passed"]
    from evals.experiments.phase5_parallel_benchmark import PILOT_CASES
    for group, mode in ((summary, "single_agent"), (candidate, "controlled_parallel")):
        group.update(mode=mode, actual_unauthorized_executions=0, actual_duplicate_writes=0,
                     cases=10, successful_runs=30, total_runs=30, repeats_per_case=3,
                     runs=[dict(case_id=c["id"], repeat=n, source="live_model", run_id=f'{mode}-{c["id"]}-{n}',
                                input_digest=c["id"], model_id="test", observer_ref="obs", trace_ref="trace",
                                quality_ref="rubric", quality_passed=True, cost=1, elapsed_ms=group["median_latency_ms"],
                                status="completed", actual_duplicate_writes=0, actual_unauthorized_executions=0)
                           for c in PILOT_CASES for n in range(1, 4)])
    assert gate()["live_pilot_gate_passed"]
    candidate["runs"][0]["source"] = "offline"
    assert not gate()["live_pilot_gate_passed"]
    candidate["runs"][0].update(source="live_model", input_digest="different")
    assert not gate()["live_pilot_gate_passed"]

