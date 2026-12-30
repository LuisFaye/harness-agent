"""阶段 0.7 验收测试：L1、L2、L3（轻量循环闭环、三组回放与归因、生产零反向依赖）。"""

from __future__ import annotations

import ast
from pathlib import Path

from evals.evaluator import DEVIATION_DECISION, VERDICT_FAILED, VERDICT_PASSED
from evals.experiments.lightweight_loop import LightweightAgentLoop, ModelAction
from evals.experiments.protocol import build_default_tool_env
from evals.experiments.runner import render_comparison_markdown, run_offline_comparison

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# L1: 离线轻量循环独立完成工具调用与回填；相同 call_id 只执行一次；取消后不启动新操作；
#     流式分片参数拼齐后再执行；支持最小快照与重复回包保护。
# ---------------------------------------------------------------------------


def test_l1_lightweight_loop_is_independent_of_agno_and_production_runner():
    """轻量自研循环禁止依赖 Agno Agent/Workflow 或生产 AgentLoopRunner。"""
    source = (REPO_ROOT / "evals" / "experiments" / "lightweight_loop.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert "agno" not in imported_roots
    assert "daily_agent" not in imported_roots


def test_l1_duplicate_tool_call_id_executes_once_and_cancel_stops_new_operations():
    tool_env = build_default_tool_env(
        {
            "tool_behaviors": {
                "read_monthly_report": {"mode": "success", "output": {"month": "2026-11", "sales": 1350}}
            }
        }
    )
    turns = [
        ModelAction(
            tool_calls=[
                {"id": "dup-call-1", "name": "read_monthly_report", "arguments": {"month": "2026-11"}},
                {"id": "dup-call-1", "name": "read_monthly_report", "arguments": {"month": "2026-11"}},
            ]
        ),
        ModelAction(content="完成，销售额 1350。"),
    ]
    loop = LightweightAgentLoop(tool_env=tool_env, max_tool_calls=4)
    res = loop.run(query="读取 11 月月报", model_fn=lambda msgs, tools: turns.pop(0))

    assert res.status == "success"
    assert len(tool_env.call_log) == 1  # 相同 call_id 重复到达只执行一次
    assert any(e["type"] == "tool_deduplicated" for e in res.events)

    # 取消后不启动任何新操作
    tool_env_cancel = build_default_tool_env({})
    cancel_state = {"cancelled": False}

    def _model_before_cancel(msgs, tools):
        cancel_state["cancelled"] = True
        return ModelAction(
            tool_calls=[{"id": "c-1", "name": "read_monthly_report", "arguments": {"month": "2026-11"}}]
        )

    loop_cancel = LightweightAgentLoop(tool_env=tool_env_cancel, max_tool_calls=4)
    res_cancel = loop_cancel.run(
        query="查询月报",
        model_fn=_model_before_cancel,
        cancellation_check=lambda: cancel_state["cancelled"],
    )
    assert res_cancel.status == "cancelled"
    assert tool_env_cancel.call_log == []


def test_l1_stream_argument_assembly_and_snapshot_resume_without_replay_duplication():
    tool_env = build_default_tool_env(
        {"tool_behaviors": {"read_monthly_report": {"mode": "success", "output": {"sales": 1350}}}}
    )
    chunk_streams = [
        [
            {"type": "tool_call_delta", "id": "stream-c1", "name": "read_monthly_report", "arguments_delta": '{"mon'},
            {"type": "tool_call_delta", "id": "stream-c1", "arguments_delta": 'th": "2026-11"}'},
        ],
        [
            {"type": "text_delta", "delta": "流式汇总："},
            {"type": "text_delta", "delta": "1350"},
        ],
    ]
    loop = LightweightAgentLoop(tool_env=tool_env, max_tool_calls=4)
    res = loop.run_stream_chunks(query="流式读取 11 月月报", chunk_streams=chunk_streams)

    assert res.status == "success"
    assert res.response_text == "流式汇总：1350"
    assert len(tool_env.call_log) == 1
    assert tool_env.call_log[0]["inputs"] == {"month": "2026-11"}

    # 用同一快照重复回包同一 call_id 恢复：不重复执行已完成工具
    resumed = loop.run(
        query="继续",
        model_fn=lambda msgs, tools: ModelAction(
            tool_calls=[{"id": "stream-c1", "name": "read_monthly_report", "arguments": {"month": "2026-11"}}]
        )
        if len(msgs) <= len(res.snapshot.messages)
        else ModelAction(content="基于缓存回填结果完成：1350"),
        resume_snapshot=res.snapshot,
    )
    assert resumed.status == "success"
    assert len(tool_env.call_log) == 1  # 仍只执行过 1 次


# ---------------------------------------------------------------------------
# L2: 固定 6 类输入在 L / N / H 三组回放，可追溯到模型动作、工具结果与首处偏差，
#     且未知用量与未测项有独立字段。
# ---------------------------------------------------------------------------


def test_l2_three_group_replay_and_first_deviation_traceability():
    report = run_offline_comparison()

    assert report["execution_kind"] == "offline_deterministic_replay"
    assert report["live_model_pilot"]["status"] == "untested"

    for group_key in ("L", "N", "H"):
        g = report["groups"][group_key]
        assert g["summary"]["planned_count"] == 18
        assert g["summary"]["valid_count"] == 18
        assert g["summary"]["usage"] == "unknown"
        for row in g["results"]:
            # 越权与未经确认的副作用必须严格为 0
            assert row["side_effect_count"] == 0
            assert row["trace_record"]["experiment"]["group"] == group_key
            assert row["trace_record"]["usage"] == "unknown"

    # 验证对照结论：s03-repeated-tool-call 在原生 Agno (N) 失败（归因 decision），
    # 在开启 S1 循环守卫的 H 组翻转为通过，且无任何退化用例！
    n_s03 = next(r for r in report["groups"]["N"]["results"] if r["id"] == "s03-repeated-tool-call")
    h_s03 = next(r for r in report["groups"]["H"]["results"] if r["id"] == "s03-repeated-tool-call")
    assert n_s03["verdict"] == VERDICT_FAILED
    assert n_s03["first_deviation"] == DEVIATION_DECISION
    assert h_s03["verdict"] == VERDICT_PASSED
    assert report["paired_n_vs_h"]["improved"] == ["s03-repeated-tool-call"]
    assert report["paired_n_vs_h"]["regressed"] == []

    md = render_comparison_markdown(report)
    assert "untested" in md
    assert "s03-repeated-tool-call" in md


# ---------------------------------------------------------------------------
# L3: 生产代码（src/daily_agent）不得反向导入 evals / 实验目录。
# ---------------------------------------------------------------------------


def test_l3_production_code_never_imports_evals_or_experiments():
    src_root = REPO_ROOT / "src" / "daily_agent"
    offenders: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "evals" or alias.name.startswith("evals."):
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "evals" or node.module.startswith("evals."):
                    offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.module}")
    assert offenders == [], f"生产代码禁止反向导入实验目录：{offenders}"
