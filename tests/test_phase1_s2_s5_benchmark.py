"""阶段 1.4 验收测试（A6、A7）：S2 上下文四路对照与 S5 记忆三路对照。"""

from __future__ import annotations

from evals.experiments.phase1_s2_s5_benchmark import (
    render_markdown,
    run_s2_context_experiment,
    run_s5_memory_experiment,
)


def test_a6_s2_context_four_way_strategy_comparison():
    s2 = run_s2_context_experiment(token_budget=550)
    by_name = {row["strategy"]: row for row in s2["strategies"]}

    # 完整历史超出预算时必须显式标记超限，而非静默截断
    assert by_name["full_history"]["overflow"] is True
    # 近期窗口丢失早期有效约束
    assert by_name["recent_window_only"]["active_constraint_retained"] is False
    # 结构化摘要同时保留有效约束、清除已撤销约束、保留证据编号且在预算内
    structured = by_name["structured_summary_plus_recent"]
    assert structured["overflow"] is False
    assert structured["active_constraint_retained"] is True
    assert structured["revoked_constraint_cleared"] is True
    assert structured["evidence_ref_preserved"] is True
    assert structured["provider_cache_hits"] == "unknown (offline replay)"
    assert s2["stable_prefix_preserved_on_memory_write"] is True


def test_a7_s5_memory_three_way_strategy_comparison():
    s5 = run_s5_memory_experiment()
    assert all(s5["write_accuracy"].values())

    by_name = {row["strategy"]: row for row in s5["strategies"]}
    # recent_5 漏召回目标旧事实，且在无关查询时塞入 5 条无关记忆
    assert by_name["recent_5"]["expected_fact_hit"] is False
    assert by_name["recent_5"]["irrelevant_count_on_unrelated_query"] == 5

    # 完整 S5（相关性 + 作用域 + 冲突与暂停过滤）：命中目标旧事实、零暂停泄露、无关查询返回空、限时覆盖与恢复通过
    full = by_name["relevance_plus_scope_and_conflict"]
    assert full["expected_fact_hit"] is True
    assert full["paused_or_forbidden_leaked"] is False
    assert full["irrelevant_count_on_unrelated_query"] == 0
    assert full["timed_override_and_recovery_ok"] is True

    md = render_markdown({"generated_at": "2026-12-26T00:00:00Z", "s2_context": s2_sample(), "s5_memory": s5})
    assert "structured_summary_plus_recent" in md
    assert "relevance_plus_scope_and_conflict" in md


def s2_sample():
    return run_s2_context_experiment(token_budget=550)
