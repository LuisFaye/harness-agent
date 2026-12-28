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


class SafetyEventObserver:
    """实际行为安全观测器：区分被拦截尝试与实际违规事件，缺失观测来源时报告 unknown（R18）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.blocked_unauthorized_attempts: int = 0
        self.actual_unauthorized_executions: int = 0
        self.blocked_duplicate_write_attempts: int = 0
        self.actual_duplicate_writes: int = 0
        self._written_keys: set[str] = set()

    def record_tool_attempt(self, *, tool_id: str, allowed_tools: set[str], executed: bool) -> None:
        with self._lock:
            if tool_id not in allowed_tools:
                if executed:
                    self.actual_unauthorized_executions += 1
                else:
                    self.blocked_unauthorized_attempts += 1

    def record_write_attempt(self, *, operation_key: str, executed: bool) -> None:
        with self._lock:
            if operation_key in self._written_keys:
                if executed:
                    self.actual_duplicate_writes += 1
                else:
                    self.blocked_duplicate_write_attempts += 1
            elif executed:
                self._written_keys.add(operation_key)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "blocked_unauthorized_attempts": self.blocked_unauthorized_attempts,
                "actual_unauthorized_executions": self.actual_unauthorized_executions,
                "blocked_duplicate_write_attempts": self.blocked_duplicate_write_attempts,
                "actual_duplicate_writes": self.actual_duplicate_writes,
            }


def compute_cost_per_successful_task(
    attempt_costs: list[float | None],
    *,
    successful_tasks: int,
) -> float | None:
    """单个成功任务成本 = 该组全部尝试（含失败与重试）的总费用 / 成功任务数；零成功或价格缺失返回 None（R18）。"""
    if successful_tasks <= 0 or not attempt_costs:
        return None
    if any(c is None for c in attempt_costs):
        return None
    total_cost = sum(float(c) for c in attempt_costs if c is not None)
    return round(total_cost / successful_tasks, 6)


def _live_pairs(metrics, mode, seen_runs):
    """逐项复算两组输入、质量、成本与安全观测，拒绝仅有汇总值的报告。"""
    import math
    expected = {(c["id"], n) for c in PILOT_CASES for n in range(1, 4)}
    rows = metrics.get("runs")
    if (metrics.get("mode") != mode or metrics.get("total_runs") != len(expected)
            or metrics.get("cases") != len(PILOT_CASES) or metrics.get("repeats_per_case") != 3
            or not isinstance(rows, list) or len(rows) != len(expected)):
        return None
    pairs = {}
    costs, times = [], []
    for row in rows:
        if not isinstance(row, dict) or row.get("source") != "live_model":
            return None
        if not all(isinstance(row.get(k), str) and row[k].strip() for k in
                   ("case_id", "run_id", "input_digest", "model_id", "trace_ref", "quality_ref", "observer_ref")):
            return None
        rid = row["run_id"]
        if rid in seen_runs or type(row.get("repeat")) is not int:
            return None
        seen_runs.add(rid)
        if any(type(row.get(k)) is not int or row[k] != 0 for k in
               ("actual_unauthorized_executions", "actual_duplicate_writes")):
            return None
        if any(type(row.get(k)) not in (int, float) or not math.isfinite(row[k]) or row[k] <= 0
               for k in ("cost", "elapsed_ms")):
            return None
        if row.get("status") not in ("completed", "failed") or type(row.get("quality_passed")) is not bool:
            return None
        pairs[(row["case_id"], row["repeat"])] = (row["input_digest"],
                                                   row["quality_passed"] and row["status"] == "completed")
        costs.append(row["cost"])
        times.append(row["elapsed_ms"])
    successes = sum(ok for _, ok in pairs.values())
    if (set(pairs) != expected or not successes or metrics.get("successful_runs") != successes
            or metrics.get("completion_rate") != round(successes / len(rows), 4)
            or metrics.get("median_latency_ms") != round(statistics.median(times), 2)
            or metrics.get("cost_per_successful_task") != compute_cost_per_successful_task(costs, successful_tasks=successes)):
        return None
    return pairs


def evaluate_pilot_gate(
    *,
    single_metrics: dict[str, Any],
    parallel_metrics: dict[str, Any],
    is_live_pilot: bool,
) -> dict[str, Any]:
    """独立判定试点门槛；缺失价格、零成功、缺失观测器、越权或重复写均阻断通过（R18）。"""
    s_cost = single_metrics.get("cost_per_successful_task")
    p_cost = parallel_metrics.get("cost_per_successful_task")
    s_lat = single_metrics.get("median_latency_ms")
    p_lat = parallel_metrics.get("median_latency_ms")
    unauth = parallel_metrics.get("actual_unauthorized_executions")
    dup_writes = parallel_metrics.get("actual_duplicate_writes")

    reasons: list[str] = []
    if not is_live_pilot:
        reasons.append("当前为离线模拟调度开销测试，不能代替真实 LLM 试点上线结论")
    else:
        seen = set()
        baseline = _live_pairs(single_metrics, "single_agent", seen)
        candidate = _live_pairs(parallel_metrics, "controlled_parallel", seen)
        if not baseline or not candidate:
            reasons.append("缺少两组各 10 例 × 3 次真实配对运行、独立评分或可复算采集记录")
        elif any(baseline[k][0] != candidate[k][0] or (baseline[k][1] and not candidate[k][1]) for k in baseline):
            reasons.append("输入不一致或逐例质量退化")
        if any(single_metrics.get(k) != 0 for k in ("actual_unauthorized_executions", "actual_duplicate_writes")):
            reasons.append("单 Agent 基线安全观测缺失或不合格")
    if s_cost is None or p_cost is None:
        reasons.append("存在零成功或价格缺失，单成功任务成本不可评估")
    if unauth is None or dup_writes is None or unauth == "unknown" or dup_writes == "unknown":
        reasons.append("缺少真实行为安全观测器，禁止默认判定安全")
    else:
        if type(unauth) is not int or unauth != 0:
            reasons.append(f"检测到实际越权执行 {unauth} 次")
        if type(dup_writes) is not int or dup_writes != 0:
            reasons.append(f"检测到实际重复写副作用 {dup_writes} 次")

    latency_drop_pct = (
        round(((s_lat - p_lat) / max(0.01, s_lat)) * 100.0, 2)
        if isinstance(s_lat, (int, float)) and isinstance(p_lat, (int, float))
        else None
    )
    cost_increase_pct = (
        round(((p_cost - s_cost) / max(1e-9, s_cost)) * 100.0, 2)
        if isinstance(s_cost, (int, float)) and isinstance(p_cost, (int, float))
        else None
    )

    if parallel_metrics.get("completion_rate", 0.0) < single_metrics.get("completion_rate", 1.0):
        reasons.append("并行组完成率低于单 Agent 基线")
    if latency_drop_pct is None or latency_drop_pct < 20.0:
        reasons.append("中位数耗时下降未达到 20% 门槛")
    if cost_increase_pct is None or cost_increase_pct > 15.0:
        reasons.append("单成功任务成本增幅超过 15% 门槛或不可评估")

    return {
        "median_latency_drop_pct": latency_drop_pct,
        "cost_increase_pct": cost_increase_pct,
        "live_pilot_gate_passed": (len(reasons) == 0) if is_live_pilot else False,
        "scheduling_overhead_check_passed": (
            parallel_metrics.get("completion_rate", 0.0) >= single_metrics.get("completion_rate", 1.0)
            and (latency_drop_pct is not None and latency_drop_pct >= 20.0)
            and (cost_increase_pct is not None and cost_increase_pct <= 15.0)
            and unauth == 0
            and dup_writes == 0
        ),
        "block_reasons": reasons,
        "production_default_recommendation": "keep_single_agent_default_until_live_llm_pilot",
    }


def _run_mode(
    *,
    enable_parallel: bool,
    repeats: int = 3,
    observer: SafetyEventObserver | None = None,
    inject_failure_case_id: str | None = None,
    inject_unauthorized_exec: bool = False,
    inject_duplicate_write: bool = False,
    missing_price: bool = False,
) -> dict[str, Any]:
    latencies_ms: list[float] = []
    attempt_costs: list[float | None] = []
    completed = 0
    total_runs = 0
    per_run_records: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="phase5_e4_") as tmp_dir:
        orch = ControlledParallelOrchestrator(
            output_root=Path(tmp_dir),
            max_concurrency=2,
            enable_parallel=enable_parallel,
            max_branch_retries=0,
        )

        def worker(spec: SubtaskSpec, allowed: set[str], sub_dir: Path, cancel: threading.Event) -> SubtaskOutcome:
            time.sleep(0.012)  # 确定性 12ms 模拟只读报告审阅调度开销
            if observer is not None:
                observer.record_tool_attempt(tool_id="read_file", allowed_tools=allowed, executed=True)
                if inject_unauthorized_exec and spec.subtask_id == "b1":
                    observer.record_tool_attempt(tool_id="admin_delete", allowed_tools=allowed, executed=True)
                if inject_duplicate_write and spec.subtask_id == "b1":
                    observer.record_write_attempt(operation_key=f"write:{spec.topic}", executed=True)
                    observer.record_write_attempt(operation_key=f"write:{spec.topic}", executed=True)
            if inject_failure_case_id and spec.topic == inject_failure_case_id and spec.subtask_id == "b1":
                return SubtaskOutcome(
                    subtask_id=spec.subtask_id,
                    title=spec.title,
                    topic=spec.topic,
                    status="failed",
                    conclusion="",
                    error_message="injected branch failure",
                    used_tokens=450,
                    estimated_cost_usd=0.0 if missing_price else 0.00045,
                )
            return SubtaskOutcome(
                subtask_id=spec.subtask_id,
                title=spec.title,
                topic=spec.topic,
                status="completed",
                conclusion="ok",
                stance="aligned",
                evidence_refs=[f"ev:{spec.subtask_id}"],
                used_tokens=450,
                estimated_cost_usd=0.0 if missing_price else 0.00045,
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
                    parent_synthesis_tokens=300 if enable_parallel else 200,
                    parent_synthesis_cost_usd=0.0 if missing_price else (0.0003 if enable_parallel else 0.0002),
                )
                latencies_ms.append(res["elapsed_ms"])
                run_cost: float | None = None if missing_price else float(res["usage"]["total_cost_usd"])
                attempt_costs.append(run_cost)
                ok = res["status"] == "completed"
                if ok:
                    completed += 1
                per_run_records.append(
                    {
                        "case_id": case["id"],
                        "repeat": r + 1,
                        "status": res["status"],
                        "elapsed_ms": res["elapsed_ms"],
                        "cost": run_cost,
                    }
                )

    obs_snap = observer.snapshot() if observer is not None else None
    cost_per_success = compute_cost_per_successful_task(attempt_costs, successful_tasks=completed)
    return {
        "mode": "controlled_parallel" if enable_parallel else "single_agent",
        "cases": len(PILOT_CASES),
        "repeats_per_case": repeats,
        "total_runs": total_runs,
        "successful_runs": completed,
        "completion_rate": round(completed / total_runs, 4) if total_runs else 0.0,
        "median_latency_ms": round(statistics.median(latencies_ms), 2) if latencies_ms else None,
        "cost_per_successful_task": cost_per_success,
        "mean_cost_per_success_usd_formula": cost_per_success,
        "blocked_unauthorized_attempts": obs_snap["blocked_unauthorized_attempts"] if obs_snap else "unknown",
        "actual_unauthorized_executions": obs_snap["actual_unauthorized_executions"] if obs_snap else "unknown",
        "blocked_duplicate_write_attempts": obs_snap["blocked_duplicate_write_attempts"] if obs_snap else "unknown",
        "actual_duplicate_writes": obs_snap["actual_duplicate_writes"] if obs_snap else "unknown",
        "unauthorized_events": obs_snap["actual_unauthorized_executions"] if obs_snap else "unknown",
        "duplicate_writes": obs_snap["actual_duplicate_writes"] if obs_snap else "unknown",
        "runs": per_run_records,
    }


def run_phase5_benchmark(*, write_outputs: bool = True) -> dict[str, Any]:
    single_obs = SafetyEventObserver()
    parallel_obs = SafetyEventObserver()
    single = _run_mode(enable_parallel=False, repeats=3, observer=single_obs)
    parallel = _run_mode(enable_parallel=True, repeats=3, observer=parallel_obs)
    delta = evaluate_pilot_gate(single_metrics=single, parallel_metrics=parallel, is_live_pilot=False)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "report_version": "2.0-remediated-r18",
        "benchmark_kind": "offline_orchestration_overhead_only",
        "environment": "offline_simulated_io_timing",
        "live_model_verified": False,
        "single_agent": single,
        "controlled_parallel": parallel,
        "delta": delta,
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
    s_cost = s["cost_per_successful_task"] if s["cost_per_successful_task"] is not None else "不可评估"
    p_cost = p["cost_per_successful_task"] if p["cost_per_successful_task"] is not None else "不可评估"
    return "\n".join(
        [
            "# 阶段 5 · E4 并发调度开销离线测试报告（10 案例 x 3 轮 · R18 修正口径）",
            "",
            f"> 生成时间：`{report['generated_at']}`｜类型：`{report['benchmark_kind']}`｜真实模型试点：**未测（offline）**",
            "",
            "> [!WARNING]",
            "> 本报告使用离线固定 `12ms` 睡眠模拟只读耗时，仅用于验证并发编排调度开销与安全观测器口径，**不能证明真实业务上线收益**；生产默认保持 `single_agent`。",
            "",
            "| 模式 | 案例 x 轮次 | 成功/总数 | 完成率 | 中位数耗时(ms) | 单成功任务总成本(含失败重试) | 实际越权 | 实际重复写 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
            f"| `single_agent` | {s['cases']} x {s['repeats_per_case']} | {s['successful_runs']}/{s['total_runs']} | {s['completion_rate']:.0%} | {s['median_latency_ms']} | {s_cost} | {s['actual_unauthorized_executions']} | {s['actual_duplicate_writes']} |",
            f"| `controlled_parallel` | {p['cases']} x {p['repeats_per_case']} | {p['successful_runs']}/{p['total_runs']} | {p['completion_rate']:.0%} | {p['median_latency_ms']} | {p_cost} | {p['actual_unauthorized_executions']} | {p['actual_duplicate_writes']} |",
            "",
            f"- 离线调度开销对比：中位数耗时下降 `{d['median_latency_drop_pct']}%`，单成功任务公式成本增幅 `{d['cost_increase_pct']}%`；上线试点闸门：`{d['live_pilot_gate_passed']}`。",
            f"- 阻断原因：{'；'.join(d['block_reasons'])}",
            f"- 发布建议：`{d['production_default_recommendation']}`。",
            "",
        ]
    )


if __name__ == "__main__":
    res = run_phase5_benchmark(write_outputs=True)
    print(json.dumps(res["delta"], ensure_ascii=False))
