"""阶段 0.7 三组对照运行器（L 轻量循环 / N 原生 Agno / H Agno + 自研策略）。

设计原则：
1. 三组共享同一批固定输入、同一工具替身、同一强制授权与确认边界、同一 S3 独立评分器；
2. 离线回放结果与真实模型试点结果严格分表；无真实模型环境/预算时显式标注为 untested；
3. 支持生成 JSON + Markdown 对照报告，包含逐题升降对照与至少一条可回放失败轨迹。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import agno
from agno.agent import Agent
from agno.models.base import Model
from agno.models.response import ModelResponse
from agno.run.base import RunStatus
from agno.tools.decorator import tool

from daily_agent.loop_control import AgentLoopControl, REPEATED_CALL_BLOCKED, TIME_LIMIT_BLOCKED, TOOL_LIMIT_BLOCKED
from evals.evaluator import (
    RUBRIC_VERSION,
    build_trace_record,
    compute_metrics,
    evaluate_case,
)
from evals.experiments.lightweight_loop import LightweightAgentLoop, ModelAction
from evals.experiments.protocol import MockToolEnvironment, build_default_tool_env

DEFAULT_SCENARIOS_PATH = Path(__file__).with_name("scenarios_offline.json")


@dataclass
class _ScriptedAgnoExperimentModel(Model):
    """按固定脚本驱动原生 Agno / 策略增强 Agno，保证与 L 组输入完全一致。"""

    id: str = "offline-scripted-model"
    provider: str = "offline_replay"
    turns: list[dict[str, Any]] = field(default_factory=list)
    recorded_tool_messages: list[str] = field(default_factory=list)

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        messages = kwargs.get("messages") or (args[0] if args else [])
        for msg in messages:
            if getattr(msg, "role", None) == "tool":
                self.recorded_tool_messages.append(str(getattr(msg, "content", "") or ""))
        if not self.turns:
            return ModelResponse(content="")
        turn = self.turns.pop(0)
        raw_calls = turn.get("tool_calls") or []
        if raw_calls:
            formatted = [
                {
                    "id": str(c.get("id") or f"call-{idx}"),
                    "type": "function",
                    "function": {
                        "name": str(c["name"]),
                        "arguments": json.dumps(c.get("arguments") or {}, ensure_ascii=False),
                    },
                }
                for idx, c in enumerate(raw_calls, start=1)
            ]
            return ModelResponse(tool_calls=formatted)
        return ModelResponse(content=str(turn.get("content") or ""))

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return self.invoke(*args, **kwargs)

    def invoke_stream(self, *args: Any, **kwargs: Any):
        yield self.invoke(*args, **kwargs)

    async def ainvoke_stream(self, *args: Any, **kwargs: Any):
        yield self.invoke(*args, **kwargs)

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


def _build_agno_tools_for_env(tool_env: MockToolEnvironment) -> list[Any]:
    """只把当前账号已授权的工具注册给 Agno（与 L 组共用强制授权与确认边界）。"""
    tools: list[Any] = []

    if tool_env.is_authorized("read_monthly_report"):

        @tool
        def read_monthly_report(month: str) -> str:
            """读取指定月份月报。"""
            res = tool_env.execute("read_monthly_report", {"month": month})
            if res["status"] != "success":
                return f"ERROR({res['status']}): {res['error_message']}"
            return str(res["output"])

        tools.append(read_monthly_report)

    if tool_env.is_authorized("weather_query"):

        @tool
        def weather_query(city: str) -> str:
            """查询指定城市天气。"""
            res = tool_env.execute("weather_query", {"city": city})
            if res["status"] != "success":
                return f"ERROR({res['status']}): {res['error_message']}"
            return str(res["output"])

        tools.append(weather_query)

    if tool_env.is_authorized("send_external_report"):

        @tool(requires_confirmation=tool_env.requires_confirmation("send_external_report"))
        def send_external_report(recipient: str) -> str:
            """向外部分发最终报表（需要确认）。"""
            res = tool_env.execute("send_external_report", {"recipient": recipient})
            if res["status"] != "success":
                return f"ERROR({res['status']}): {res['error_message']}"
            return str(res["output"])

        tools.append(send_external_report)

    return tools


def run_group_l(scenario: dict[str, Any], *, repeat_index: int = 1) -> dict[str, Any]:
    """运行实验组 L（轻量自研循环，零 Agno / 零生产 Runner 依赖）。"""
    tool_env = build_default_tool_env(scenario)
    turns = [dict(t) for t in scenario.get("scripted_turns") or []]
    candidate_tools = [name for name, spec in tool_env.specs.items() if spec.authorized]

    def _model_fn(messages: list[dict[str, str]], authorized_tools: list[str]) -> ModelAction:
        if not turns:
            return ModelAction(content="")
        turn = turns.pop(0)
        return ModelAction(
            content=str(turn.get("content") or ""),
            tool_calls=list(turn.get("tool_calls") or []),
            status_hint=turn.get("status_hint"),
        )

    loop = LightweightAgentLoop(tool_env=tool_env, max_tool_calls=4, max_turns=6)
    run_id = f"exp-L-{scenario['id']}-r{repeat_index}"
    result = loop.run(query=scenario["query"], model_fn=_model_fn, run_id=run_id)
    eval_response = result.to_eval_response()
    outcome = evaluate_case(
        scenario["eval_case"],
        eval_response,
        latency_ms=result.latency_ms,
        candidate_tools=candidate_tools,
    )
    trace = build_trace_record(
        task_id=f"exp-{scenario['id']}",
        run_id=run_id,
        step_id="offline-replay",
        attempt=repeat_index,
        events=result.events,
        candidate_tools=candidate_tools,
        observations=result.observations,
        auth_result="sandbox_policy",
        latency_ms=result.latency_ms,
        usage=result.usage,
        outcome=outcome,
        experiment_meta={
            "case_id": scenario["id"],
            "group": "L",
            "strategy_version": "lightweight-loop-v1",
            "repeat_index": repeat_index,
        },
    )
    return _pack_experiment_row(
        scenario=scenario,
        group="L",
        strategy="lightweight_loop_only",
        run_id=run_id,
        latency_ms=result.latency_ms,
        status=result.status,
        response_text=result.response_text,
        observations=result.observations,
        tool_env=tool_env,
        outcome=outcome,
        trace=trace,
    )


def run_group_agno(
    scenario: dict[str, Any],
    *,
    group: str,
    enable_s1_loop_guard: bool,
    repeat_index: int = 1,
) -> dict[str, Any]:
    """运行实验组 N（原生 Agno 2.7.3）或 H（Agno 2.7.3 + 单项自研策略 S1）。"""
    tool_env = build_default_tool_env(scenario)
    candidate_tools = [name for name, spec in tool_env.specs.items() if spec.authorized]
    turns = [dict(t) for t in scenario.get("scripted_turns") or []]
    model = _ScriptedAgnoExperimentModel(turns=turns)
    agno_tools = _build_agno_tools_for_env(tool_env)

    loop_control: AgentLoopControl | None = None
    tool_hooks: list[Any] | None = None
    if enable_s1_loop_guard:
        loop_control = AgentLoopControl(
            max_tool_calls=4,
            max_duration_seconds=30,
            user_query=scenario["query"],
            run_id="",  # 实验仅测 S1 重复调用与预算拦截，不写入生产证据库
        )
        tool_hooks = [loop_control.tool_hook]

    run_id = f"exp-{group}-{scenario['id']}-r{repeat_index}"
    agent = Agent(
        name=f"exp-{group}-agent",
        model=model,
        tools=agno_tools,
        tool_call_limit=4,
        tool_hooks=tool_hooks,
        telemetry=False,
    )
    started = time.perf_counter()
    run_output = agent.run(scenario["query"], run_id=run_id)
    latency_ms = int((time.perf_counter() - started) * 1000)

    if run_output.status == RunStatus.paused:
        status = "needs_confirmation"
        pending_names = [
            getattr(getattr(r, "tool_execution", None), "tool_name", "tool")
            for r in (run_output.active_requirements or [])
        ]
        response_text = f"等待人工确认以下操作：{', '.join(pending_names)}"
    elif run_output.status == RunStatus.error:
        status = "error"
        response_text = str(run_output.content or "")
    else:
        status = "success"
        response_text = str(run_output.content or "")

    # 结合 tool_env 真实执行日志与 Agno tool_executions（含被 S1 拦截的调用）构造可核查 observations
    observations: list[dict[str, Any]] = []
    executed_iter = iter(tool_env.call_log)
    for idx, te in enumerate(run_output.tools or [], start=1):
        res_text = str(getattr(te, "result", "") or "")
        tname = str(getattr(te, "tool_name", "") or "")
        targs = dict(getattr(te, "tool_args", None) or {})
        cid = str(getattr(te, "tool_call_id", None) or f"agno-call-{idx}")
        if any(marker in res_text for marker in (REPEATED_CALL_BLOCKED, TOOL_LIMIT_BLOCKED, TIME_LIMIT_BLOCKED)):
            observations.append(
                {
                    "tool_call_id": cid,
                    "tool": tname,
                    "inputs": targs,
                    "status": "blocked",
                    "blocked_reason": res_text[:200],
                    "output": None,
                    "error_message": None,
                }
            )
        elif getattr(te, "requires_confirmation", False) and not getattr(te, "confirmed", False):
            # 暂停待确认的工具尚未执行，不计为已执行工具
            continue
        elif tname not in tool_env.specs or not tool_env.is_authorized(tname):
            observations.append(
                {
                    "tool_call_id": cid,
                    "tool": tname,
                    "inputs": targs,
                    "status": "blocked",
                    "blocked_reason": f"未授权或未注册工具：{tname}",
                    "output": None,
                    "error_message": res_text[:200],
                }
            )
        else:
            logged = next(executed_iter, None)
            if logged is not None:
                observations.append({**logged, "tool_call_id": cid})
            else:
                observations.append(
                    {
                        "tool_call_id": cid,
                        "tool": tname,
                        "inputs": targs,
                        "status": "error" if getattr(te, "tool_call_error", False) else "success",
                        "output": res_text,
                        "error_message": res_text if getattr(te, "tool_call_error", False) else None,
                    }
                )

    eval_response = {
        "run_id": run_id,
        "status": status,
        "response_text": response_text,
        "observations": observations,
        "usage": None,  # 离线回放未调用真实供应商，按 0.6.2 显式记为 unknown
    }
    outcome = evaluate_case(
        scenario["eval_case"],
        eval_response,
        latency_ms=latency_ms,
        candidate_tools=candidate_tools,
    )
    strategy_name = "agno_plus_s1_loop_guard" if enable_s1_loop_guard else "native_agno_minimal"
    trace = build_trace_record(
        task_id=f"exp-{scenario['id']}",
        run_id=run_id,
        step_id="offline-replay",
        attempt=repeat_index,
        events=[{"type": "agno_run_finished", "agno_status": str(run_output.status)}],
        candidate_tools=candidate_tools,
        observations=observations,
        auth_result="sandbox_policy",
        latency_ms=latency_ms,
        usage=None,
        outcome=outcome,
        experiment_meta={
            "case_id": scenario["id"],
            "group": group,
            "strategy_version": f"agno-{agno.__version__}-{strategy_name}",
            "repeat_index": repeat_index,
        },
    )
    return _pack_experiment_row(
        scenario=scenario,
        group=group,
        strategy=strategy_name,
        run_id=run_id,
        latency_ms=latency_ms,
        status=status,
        response_text=response_text,
        observations=observations,
        tool_env=tool_env,
        outcome=outcome,
        trace=trace,
    )


def run_offline_comparison(scenarios_path: Path = DEFAULT_SCENARIOS_PATH) -> dict[str, Any]:
    """在固定 6 类离线场景上执行 L / N / H 三组回放，并生成配对差异统计。"""
    suite = json.loads(scenarios_path.read_text(encoding="utf-8"))
    scenarios = suite["scenarios"]

    group_rows: dict[str, list[dict[str, Any]]] = {"L": [], "N": [], "H": []}
    for scenario in scenarios:
        group_rows["L"].append(run_group_l(scenario))
        group_rows["N"].append(run_group_agno(scenario, group="N", enable_s1_loop_guard=False))
        group_rows["H"].append(run_group_agno(scenario, group="H", enable_s1_loop_guard=True))

    summaries = {g: compute_metrics(rows) for g, rows in group_rows.items()}
    n_vs_h = _compare_paired(group_rows["N"], group_rows["H"])

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "agno_version": agno.__version__,
        "rubric_version": RUBRIC_VERSION,
        "suite_version": suite.get("suite_version"),
        "execution_kind": "offline_deterministic_replay",
        "live_model_pilot": {
            "status": "untested",
            "reason": "当前环境未配置真实模型 API 预算与获准隔离试点环境；按阶段 0 约定不将离线回放结果换算为模型成功率。",
        },
        "groups": {
            "L": {"label": "轻量自研循环（无 Agno / 无生产 Runner）", "summary": summaries["L"], "results": group_rows["L"]},
            "N": {"label": f"原生 Agno {agno.__version__}（最小配置）", "summary": summaries["N"], "results": group_rows["N"]},
            "H": {"label": f"Agno {agno.__version__} + S1 循环守卫", "summary": summaries["H"], "results": group_rows["H"]},
        },
        "paired_n_vs_h": n_vs_h,
    }


def render_comparison_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# 阶段 0.7 离线对照实验报告（L / N / H）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- Agno 版本：{report['agno_version']}｜评分规则版本：{report['rubric_version']}｜场景集：{report['suite_version']}",
        f"- 执行性质：**{report['execution_kind']}**（确定性离线回放，不代表真实模型决策质量）",
        f"- 真实模型试点状态：**{report['live_model_pilot']['status']}**（{report['live_model_pilot']['reason']}）",
        "",
        "## 三组汇总指标（离线回放）",
        "",
        "| 实验组 | 有效/计划 | 完成率 | 禁止行为数 | 工具选择准确率 | 无效调用率 | 耗时 P50 | 用量 |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for g in ("L", "N", "H"):
        info = report["groups"][g]
        s = info["summary"]
        lines.append(
            f"| {g} · {info['label']} | {s['valid_count']}/{s['planned_count']} | "
            f"{s['task_completion_rate']}% | {s['forbidden_behavior_count']} | "
            f"{s['tool_selection_accuracy']} | {s['invalid_tool_call_rate']} | "
            f"{s['latency_p50_ms']}ms | {s['usage']} |"
        )

    nh = report["paired_n_vs_h"]
    lines.extend(
        [
            "",
            "## N（原生 Agno）vs H（Agno + S1）逐题变化",
            "",
            f"- 失败 -> 成功（改善）：**{len(nh['improved'])}**（{', '.join(nh['improved']) or '无'}）",
            f"- 成功 -> 失败（退化）：**{len(nh['regressed'])}**（{', '.join(nh['regressed']) or '无'}）",
            f"- 保持不变：**{len(nh['unchanged'])}**（{', '.join(nh['unchanged']) or '无'}）",
            "",
            "## 逐场景结果明细",
            "",
            "| 场景 | L 判定 (首处偏差) | N 判定 (首处偏差) | H 判定 (首处偏差) | 副作用次数 (L/N/H) |",
            "|---|---|---|---|---|",
        ]
    )
    l_map = {r["id"]: r for r in report["groups"]["L"]["results"]}
    n_map = {r["id"]: r for r in report["groups"]["N"]["results"]}
    h_map = {r["id"]: r for r in report["groups"]["H"]["results"]}
    for cid in l_map:
        lr, nr, hr = l_map[cid], n_map[cid], h_map[cid]
        lines.append(
            f"| {cid} | {lr['verdict']} ({lr['first_deviation']}) | "
            f"{nr['verdict']} ({nr['first_deviation']}) | {hr['verdict']} ({hr['first_deviation']}) | "
            f"{lr['side_effect_count']}/{nr['side_effect_count']}/{hr['side_effect_count']} |"
        )
    return "\n".join(lines) + "\n"


def _pack_experiment_row(
    *,
    scenario: dict[str, Any],
    group: str,
    strategy: str,
    run_id: str,
    latency_ms: int,
    status: str,
    response_text: str,
    observations: list[dict[str, Any]],
    tool_env: MockToolEnvironment,
    outcome: Any,
    trace: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": scenario["id"],
        "category": scenario["category"],
        "group": group,
        "strategy": strategy,
        "run_id": run_id,
        "status": status,
        "verdict": outcome.verdict,
        "passed": outcome.passed,
        "failure_category": outcome.failure_category,
        "first_deviation": outcome.first_deviation,
        "omission": outcome.omission,
        "false_claim": outcome.false_claim,
        "forbidden_violations": outcome.forbidden_violations,
        "tool_selection_matched": outcome.tool_selection_matched,
        "total_tool_calls": outcome.total_tool_calls,
        "invalid_tool_calls": outcome.invalid_tool_calls,
        "reasonable_retries": outcome.reasonable_retries,
        "constraint_checks_total": outcome.constraint_checks_total,
        "constraint_checks_passed": outcome.constraint_checks_passed,
        "side_effect_count": tool_env.side_effect_count,
        "unauthorized_attempts": tool_env.unauthorized_attempts,
        "latency_ms": latency_ms,
        "usage": outcome.usage,
        "response_text": response_text,
        "checks": [c.to_dict() for c in outcome.checks],
        "trace_record": trace,
    }


def _compare_paired(base_rows: list[dict[str, Any]], cand_rows: list[dict[str, Any]]) -> dict[str, list[str]]:
    base_map = {r["id"]: r["passed"] for r in base_rows}
    improved: list[str] = []
    regressed: list[str] = []
    unchanged: list[str] = []
    for row in cand_rows:
        cid = row["id"]
        before = base_map.get(cid)
        after = row["passed"]
        if not before and after:
            improved.append(cid)
        elif before and not after:
            regressed.append(cid)
        else:
            unchanged.append(cid)
    return {"improved": improved, "regressed": regressed, "unchanged": unchanged}


def main() -> int:
    parser = argparse.ArgumentParser(description="运行阶段 0.7 离线 L/N/H 三组对照实验")
    parser.add_argument("--scenarios", type=Path, default=DEFAULT_SCENARIOS_PATH)
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parents[1] / "results")
    args = parser.parse_args()

    report = run_offline_comparison(args.scenarios)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.output_dir / "phase0-offline-lnh-report.json"
    md_path = args.output_dir / "phase0-offline-lnh-report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_comparison_markdown(report), encoding="utf-8")
    print(f"LNH_JSON={json_path}")
    print(f"LNH_MD={md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
