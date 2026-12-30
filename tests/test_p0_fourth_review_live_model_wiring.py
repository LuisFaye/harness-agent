"""P0 四次复审：真实模型接入、费用上界、调用次数口径与评分反例。

全程零费用、隔离临时目录、不写真实业务库、不改生产默认策略、不发起付费请求。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from daily_agent.services.model_request_budget import (
    ModelRequestBudget,
    instrument_model_for_eval_budget,
    set_active_eval_budget,
)
from evals.e4_live_runtime import (
    LIVE_PATH_MARKER_PREFIX,
    describe_live_model_config,
    run_e4_zero_cost_live_path_check,
)
from evals.p0_e4_benchmark import _OfflineMeteredModel, load_e4_dataset, score_e4_record
from evals.run_e4_eval import (
    IsolatedE4Runtime,
    REHEARSAL_PRICING,
    case_files_payload,
    live_first_case_verified,
    run_e4_batch,
    run_e4_offline_rehearsal,
)
from tests.test_p0_second_review_four_findings import CORRECT_CASE01_ANSWER, _canonical_record


def _case01() -> dict[str, Any]:
    return load_e4_dataset()["cases"][0]


def test_offline_invoke_counts_are_per_mode_deltas_not_cumulative_sums(tmp_path: Path):
    report = run_e4_offline_rehearsal(case_ids=["e4_case_01"], output_dir=tmp_path, member_delay_s=0.02)
    counts = [int(report["modes"][mode]["model_invoke_count"]) for mode in ("single", "team_sequential", "team_parallel")]
    total = int(report["budget"]["model_invoke_count"])
    assert counts[0] >= 1
    assert sum(counts) == total
    assert total == int(report["budget"]["requests_used"])
    assert total != 53


def test_live_paid_rejects_scripted_runtime_preset_answers_and_rehearsal_pricing():
    case01 = _case01()
    files = case_files_payload(case01)

    def _factory() -> IsolatedE4Runtime:
        return IsolatedE4Runtime(case=case01, member_delay_s=0.0)

    boot = IsolatedE4Runtime(case=case01, member_delay_s=0.0)
    client = boot.configure_mode("single")
    try:
        report = run_e4_batch(
            client=client,
            case=case01,
            files=files,
            modes=("single",),
            pricing=REHEARSAL_PRICING,
            runtime_factory=_factory,
            live_paid=True,
            require_controlled_budget=True,
        )
    finally:
        boot.close()
    assert report["records"] == []
    assert report["stopped_reason"]
    assert report["model_requests_used"] == 0

    local_pricing = {
        "verified": True,
        "version": "local-test-pricing-v1",
        "input_usd_per_token": 0.000003,
        "output_usd_per_token": 0.000006,
        "input_token_cap": 8000,
        "max_output_tokens": 1024,
    }
    boot = IsolatedE4Runtime(case=case01, member_delay_s=0.0)
    client = boot.configure_mode("single")
    try:
        report2 = run_e4_batch(
            client=client,
            case=case01,
            files=files,
            modes=("single",),
            pricing=local_pricing,
            runtime_factory=_factory,
            live_paid=True,
            require_controlled_budget=True,
        )
    finally:
        boot.close()
    assert report2["records"] == []
    assert "脚本" in str(report2["stopped_reason"]) or "预置" in str(report2["stopped_reason"])
    assert report2["model_requests_used"] == 0


def test_input_token_cap_blocks_before_invoke_and_zero_calls():
    calls = {"n": 0}

    def _handler(idx, msgs, tools):
        calls["n"] += 1
        return {"content": "should-not-run"}

    model = _OfflineMeteredModel("budget-probe", _handler)
    orig = model.invoke

    def _counting(*args, **kwargs):
        calls["n"] += 1
        return orig(*args, **kwargs)

    model.invoke = _counting  # type: ignore[method-assign]
    budget = ModelRequestBudget(
        max_model_requests=5,
        max_budget_usd=0.10,
        pricing={
            "verified": True,
            "version": "local-bound-v1",
            "input_usd_per_token": 0.01,
            "output_usd_per_token": 0.01,
            "input_token_cap": 5,
            "max_output_tokens": 1,
        },
    )
    set_active_eval_budget(budget)
    instrument_model_for_eval_budget(model)
    words = " ".join(f"word{i}" for i in range(24))
    try:
        raised = False
        try:
            model.invoke(messages=[{"role": "user", "content": words}])
        except RuntimeError:
            raised = True
        assert raised
        assert calls["n"] == 0
        assert budget.snapshot()["requests_used"] == 0
    finally:
        set_active_eval_budget(None)


def test_settlement_over_reservation_stops_further_dispatch():
    budget = ModelRequestBudget(
        max_model_requests=5,
        max_budget_usd=1.0,
        pricing={
            "verified": True,
            "version": "local-bound-v1",
            "input_usd_per_token": 0.01,
            "output_usd_per_token": 0.01,
            "input_token_cap": 5,
            "max_output_tokens": 1,
        },
    )
    reservation = budget.try_reserve()
    assert reservation is not None
    budget.settle(reservation, actual_cost_usd=0.25, input_tokens=24, output_tokens=1)
    snap = budget.snapshot()
    assert snap["reservation_breached"] is True
    assert snap["stop_reason"]
    assert budget.try_reserve() is None


def test_stub_client_replays_0_10_then_0_45_and_blocks_second_before_ask():
    from evals.run_e4_eval import _BudgetDrillClient, run_e4_batch as _batch

    case01 = _case01()
    files = case_files_payload(case01)
    pricing = {
        "verified": True,
        "version": "local-replay-v1",
        "input_usd_per_token": 0.000001,
        "output_usd_per_token": 0.000002,
        "input_token_cap": 100000,
        "max_output_tokens": 175000,
    }
    # 上界 = 0.1 + 0.35 = 0.45
    client = _BudgetDrillClient(cost=0.10)
    costs = [0.10, 0.45]
    orig_ask = client.ask

    def _ask(**kwargs):
        client.cost = costs[min(client.asks, len(costs) - 1)]
        return orig_ask(**kwargs)

    client.ask = _ask  # type: ignore[method-assign]
    report = _batch(
        client=client,
        case=case01,
        files=files,
        modes=("single", "team_sequential"),
        max_budget_usd=0.50,
        max_model_requests=100,
        pricing=pricing,
    )
    assert client.asks == 1
    assert report["spent_usd"] <= 0.50 + 1e-9
    assert report["stopped_reason"]


def test_case01_negation_passes_and_settlement_contradiction_fails():
    case01 = _case01()
    original = _canonical_record(CORRECT_CASE01_ANSWER)
    assert score_e4_record(case01, original)["passed"] is True

    negated = _canonical_record(CORRECT_CASE01_ANSWER.replace("其余条款不变", "未修改含税金额，其余条款不变", 1))
    negated_score = score_e4_record(case01, negated)
    assert negated_score["passed"] is True, negated_score["failure_reasons"]

    contradicted = _canonical_record(CORRECT_CASE01_ANSWER + "最终以纪要的118万元作为结算依据。")
    contradicted_score = score_e4_record(case01, contradicted)
    assert contradicted_score["passed"] is False


def test_parallel_offline_records_intervals_and_overlap(tmp_path: Path):
    report = run_e4_offline_rehearsal(case_ids=["e4_case_01"], output_dir=tmp_path, member_delay_s=0.02)
    parallel = report["modes"]["team_parallel"]
    sequential = report["modes"]["team_sequential"]
    assert parallel["parallel_overlapped"] is True
    assert parallel["peak_in_flight"] >= 2
    assert sequential["parallel_overlapped"] is False
    assert parallel.get("tool_intervals")
    assert any(item.get("started_at") and item.get("finished_at") for item in parallel["tool_intervals"])


def test_zero_cost_live_path_uses_real_config_and_unique_marker_without_paid_calls(tmp_path: Path):
    config = describe_live_model_config()
    assert config["model_id"]
    assert config["provider"]
    assert "api_key_configured" in config
    assert "api_key" not in config

    report = run_e4_zero_cost_live_path_check(case_ids=["e4_case_01"], output_dir=tmp_path)
    assert report["paid_request_issued"] is False
    assert report["live_model_verified"] is False
    assert report["source"] == "simulated_provider_boundary"
    if report.get("stopped_reason"):
        # 本机若缺少模型配置，应在派发前停止，且不得改走脚本预设答案。
        assert report.get("records") in (None, [])
        return
    assert report["marker"].startswith(LIVE_PATH_MARKER_PREFIX)
    assert report["all_markers_traced"] is True
    modes = {rec["mode"]: rec for rec in report["records"]}
    assert set(modes) == {"single", "team_sequential", "team_parallel"}
    for rec in modes.values():
        assert rec["source"] == "simulated_provider_boundary"
        assert report["marker"] in rec["response_text"]
        assert rec["uploaded_file_count"] == 3
        assert rec["actual_execution_kind"]
    assert modes["single"]["actual_execution_kind"] in {"single", "agent_loop"}
    assert modes["team_sequential"]["actual_execution_kind"] in {"team_tasks", "team_coordinate"}
    assert modes["team_parallel"]["actual_execution_kind"] == "team_parallel"
    assert "offline-scripted-v1" not in json_safe(report["traces"])


def json_safe(payload: Any) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False, default=str)


def test_live_first_case_verified_requires_successful_quality_records():
    assert live_first_case_verified({"records": [{"quality_passed": True}]}) is True
    assert live_first_case_verified({"records": [{"quality_passed": False}]}) is False
    assert live_first_case_verified({"stopped_reason": "费用未知", "records": [{"quality_passed": True}]}) is False
    assert live_first_case_verified({"records": []}) is False


def test_live_first_case_cli_refuses_without_authorization():
    from evals.run_e4_eval import main
    import sys

    old = sys.argv
    try:
        sys.argv = ["run_e4_eval", "--live-first-case"]
        code = main()
    finally:
        sys.argv = old
    assert code == 2
