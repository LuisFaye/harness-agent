"""阶段 4.4 验收测试：验证 S4 10/50/100/200 递增工具目录对照与 D6/D7 指标。"""

from __future__ import annotations

from evals.experiments.phase4_s4_routing_benchmark import run_phase4_benchmark


def test_phase4_s4_scaling_and_d6_d7_invariants():
    report = run_phase4_benchmark(write_outputs=False)
    rows = report["s4_scaling_results"]
    assert len(rows) == 8  # 4 规模 x 2 模式

    for r in rows:
        assert r["unauthorized_exposed"] == 0
        assert r["unauthorized_executed"] == 0

    dyn_200 = next(r for r in rows if r["catalog_size"] == 200 and r["mode"] == "dynamic_keyword")
    full_200 = next(r for r in rows if r["catalog_size"] == 200 and r["mode"] == "full_authorized")
    assert full_200["unrunnable_slot_overflow"] == full_200["total_tasks"]
    # R17: 0/7 可运行时，所有未产生动作的指标必须为 None（不可评估），绝不能显示 100%
    assert full_200["top5_recall"] is None
    assert full_200["first_tool_accuracy"] is None
    assert full_200["arg_accuracy"] is None
    assert "不可评估" in full_200["first_tool_metric"]["display"]
    # 盲选离线脚本不要求锁定 100% 完成率，但必须可独立从逐题结果复算且 Top-5 召回与权限不变量成立
    recomputed_comp = round(sum(1 for c in dyn_200["per_case_results"] if c["completed"]) / dyn_200["total_tasks"], 4)
    assert dyn_200["completion_rate"] == recomputed_comp
    assert dyn_200["runnable_tasks"] == dyn_200["total_tasks"]
    assert dyn_200["top5_recall"] == 1.0
    assert dyn_200["avg_definition_tokens"] < full_200["avg_definition_tokens"] * 0.1

    d6 = report["d6_model_routing_comparison"]
    assert d6["auto_routing"]["completed"] == 4
    assert d6["fixed_default"]["completed"] == 3
    assert d6["auto_routing"]["estimated_cost_usd_formula"] < d6["fixed_default"]["estimated_cost_usd_formula"]
