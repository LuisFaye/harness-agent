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
    assert dyn_200["completion_rate"] == 1.0
    assert dyn_200["top5_recall"] == 1.0
    assert dyn_200["avg_definition_tokens"] < full_200["avg_definition_tokens"] * 0.1

    d6 = report["d6_model_routing_comparison"]
    assert d6["auto_routing"]["completed"] == 4
    assert d6["fixed_default"]["completed"] == 3
    assert d6["auto_routing"]["estimated_cost_usd_formula"] < d6["fixed_default"]["estimated_cost_usd_formula"]
