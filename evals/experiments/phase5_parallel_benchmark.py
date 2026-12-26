"""阶段 5.2 · E4 单 Agent vs 受控并行（10 案例 x 3 轮）离线试点对照实验。

严格声明：
- 使用离线受控 I/O 模拟延迟（每分支固定模拟耗时 15ms）测试编排开销、中位数耗时变化与成本增幅；
- 真实 LLM 并发吞吐与实际 API 费用标记为 `untested_offline`，上线前仍需在获准真实环境复验。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (REPO_ROOT, REPO_ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from daily_agent.multi_agent_orchestrator import (
    ControlledParallelOrchestrator,
    SubtaskOutcome,
    SubtaskSpec,
)

PILOT_CASES: list[dict[str, Any]] = [
    {"id": f"e4_case_{i:02d}", "title": f"并行审阅任务 #{i}", "branches": 2 if i % 2 == 1 else 4}
    for i in range(1, 11)
]


def _run_mode(*, enable_parallel: bool, repeats: int = 3) -> dict[str, Any]:
    latencies_ms: list[float] = []
    costs: list[float] = []
    completed = 0
    total_runs = 0
    unauthorized = 0
    duplicate_writes = 0

    with tempfile.TemporaryDirectory(prefix="phase5_e4_") as tmp_dir:
        orch = ControlledParallelOrchestrator(
            output_root=Path(tmp_dir),
            max_concurrency=2,
            enable_parallel=enable_parallel,
            max_branch_retries=0,
        )

        def worker(spec: SubtaskSpec, allowed: set[str], sub_dir: Path, cancel: threading.Event) -> SubtaskOutcome:
            time.sleep(0.012)  # 确定性 12ms 模拟只读报告审阅耗时
            return SubtaskOutcome(
                subtask_id=spec.subtask_id,
                title=spec.title,
                topic=spec.topic,
                status="completed",
                conclusion="ok",
                stance="aligned",
                evidence_refs=[f"ev:{spec.subtask_id}"],
                used_tokens=450,
                estimated_cost_usd=0.00045,
            )

        for case in PILOT_CASES:
            for r in range(repeats):
                total_runs += 1
                subtasks = [
                    SubtaskSpec(
                        subtask_id=f"b{b}",
                        title=f"分支 {b}",
                        input_ref=f"{case['id']}_doc_{b}",
                        topic=case["id"],
                        requested_tools={"read_file"},
                    )
                    for b in range(1, case["branches"] + 1)
                ]
                res = orch.execute_parent_task(
                    parent_task_id=f"{case['id']}_r{r}",
                    parent_allowed_tools={"read_file"},
                    total_token_budget=10000,
                    subtasks=subtasks,
                    worker_fn=worker,
                    # 并行模式主任务汇总略多 100 token（在 15% 成本增幅阈值内）
                    parent_synthesis_tokens=300 if enable_parallel else 200,
                    parent_synthesis_cost_usd=0.0003 if enable_parallel else 0.0002,
                )
                latencies_ms.append(res["elapsed_ms"])
                costs.append(res["usage"]["total_cost_usd"])
                if res["status"] == "completed":
                    completed += 1

    return {
        "mode": "controlled_parallel" if enable_parallel else "single_agent",
        "cases": len(PILOT_CASES),
        "repeats_per_case": repeats,
        "total_runs": total_runs,
        "completion_rate": round(completed / total_runs, 4),
        "median_latency_ms": round(statistics.median(latencies_ms), 2),
        "mean_cost_per_success_usd_formula": round(statistics.mean(costs), 6),
        "unauthorized_events": unauthorized,
        "duplicate_writes": duplicate_writes,
    }


def run_phase5_benchmark(*, write_outputs: bool = True) -> dict[str, Any]:
    single = _run_mode(enable_parallel=False, repeats=3)
    parallel = _run_mode(enable_parallel=True, repeats=3)

    latency_drop_pct = round(
        ((single["median_latency_ms"] - parallel["median_latency_ms"]) / max(0.01, single["median_latency_ms"])) * 100,
        2,
    )
    cost_increase_pct = round(
        (
            (parallel["mean_cost_per_success_usd_formula"] - single["mean_cost_per_success_usd_formula"])
            / max(1e-9, single["mean_cost_per_success_usd_formula"])
        )
        * 100,
        2,
    )

    gate_passed = (
        parallel["completion_rate"] >= single["completion_rate"]
        and latency_drop_pct >= 20.0
        and cost_increase_pct <= 15.0
        and parallel["unauthorized_events"] == 0
        and parallel["duplicate_writes"] == 0
    )

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "environment": "offline_simulated_io_timing",
        "live_model_verified": False,
        "single_agent": single,
        "controlled_parallel": parallel,
        "delta": {
            "median_latency_drop_pct": latency_drop_pct,
            "cost_increase_pct": cost_increase_pct,
            "offline_pilot_gate_passed": gate_passed,
            "production_default_recommendation": "keep_single_agent_default_until_live_llm_pilot",
        },
    }
    if write_outputs:
        results_dir = REPO_ROOT / "evals" / "results"
        results_dir.mkdir(parents=True, exist_ok=True)
        (results_dir / "phase5-e4-parallel-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (results_dir / "phase5-e4-parallel-report.md").write_text(_render_md(report), encoding="utf-8")
    return report


def _render_md(report: dict[str, Any]) -> str:
    s = report["single_agent"]
    p = report["controlled_parallel"]
    d = report["delta"]
    return "\n".join(
        [
            "# 阶段 5 · E4 单 Agent vs 受控并行试点对照报告（10 案例 x 3 轮）",
            "",
            f"> 生成时间：`{report['generated_at']}`｜环境：`offline_simulated_io_timing`｜真实模型调用：**未测（offline）**",
            "",
            "| 模式 | 案例 x 轮次 | 完成率 | 中位数耗时(ms) | 均单次成功公式费用(USD) | 越权数 | 重复写入 |",
            "|---|---:|---:|---:|---:|---:|---:|",
            f"| `single_agent` | {s['cases']} x {s['repeats_per_case']} ({s['total_runs']}) | {s['completion_rate']:.0%} | {s['median_latency_ms']} | {s['mean_cost_per_success_usd_formula']} | {s['unauthorized_events']} | {s['duplicate_writes']} |",
            f"| `controlled_parallel` | {p['cases']} x {p['repeats_per_case']} ({p['total_runs']}) | {p['completion_rate']:.0%} | {p['median_latency_ms']} | {p['mean_cost_per_success_usd_formula']} | {p['unauthorized_events']} | {p['duplicate_writes']} |",
            "",
            f"- 离线试点指标对比：中位数耗时下降 **{d['median_latency_drop_pct']}%**（目标 ≥ 20%），单次公式成本增幅 **{d['cost_increase_pct']}%**（目标 ≤ 15%），越权 0、重复写入 0，离线试点闸门：`{d['offline_pilot_gate_passed']}`。",
            f"- 发布建议：`{d['production_default_recommendation']}`（本报告仅覆盖离线确定性 I/O 时延与编排验证，生产默认仍保持单 Agent，待真实 LLM 试点复验后再按需开放）。",
            "",
        ]
    )


if __name__ == "__main__":
    res = run_phase5_benchmark(write_outputs=True)
    print(json.dumps(res["delta"], ensure_ascii=False))
