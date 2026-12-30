"""阶段 2.5（S1）验收测试：读操作证据复用、短暂超时合理重试、缺参/越权/取消分流、写操作回执核实防重与缺证拒闭。"""

from __future__ import annotations

from daily_agent.s1_execution_policy import (
    DECISION_BLOCK_REPEAT,
    DECISION_CLARIFY,
    DECISION_DENY,
    DECISION_EXECUTE,
    DECISION_NEEDS_VERIFICATION,
    DECISION_RETRY_READ,
    DECISION_REUSE_EVIDENCE,
    DECISION_STOP_CANCELLED,
    S1ExecutionPolicy,
)


def test_s1_read_reuses_evidence_unless_version_changes_or_force_refresh():
    policy = S1ExecutionPolicy(max_tool_calls=6)

    d1 = policy.decide(tool_name="read_report", arguments={"month": "2026-11"}, input_version="sha-1")
    assert d1.action == DECISION_EXECUTE
    policy.record_outcome(
        tool_name="read_report",
        arguments={"month": "2026-11"},
        input_version="sha-1",
        status="success",
        result_summary="华东区销售额=1350",
        evidence_ref="ev-1",
    )

    # 同参数同版本 -> 复用既有证据，不浪费工具调用预算
    d2 = policy.decide(tool_name="read_report", arguments={"month": "2026-11"}, input_version="sha-1")
    assert d2.action == DECISION_REUSE_EVIDENCE
    assert "1350" in (d2.reuse_payload or "")

    # 显式实时刷新或输入版本变化 -> 允许重新读取
    d3 = policy.decide(tool_name="read_report", arguments={"month": "2026-11"}, input_version="sha-1", force_refresh=True)
    d4 = policy.decide(tool_name="read_report", arguments={"month": "2026-11"}, input_version="sha-2")
    assert d3.action == DECISION_EXECUTE
    assert d4.action == DECISION_EXECUTE


def test_s1_allows_bounded_retry_on_transient_read_timeout_and_suggests_fallback():
    policy = S1ExecutionPolicy(
        max_tool_calls=5,
        max_transient_retries=1,
        fallback_tools={"weather_primary": "weather_backup"},
    )

    assert policy.decide(tool_name="weather_primary", arguments={"city": "成都"}).action == DECISION_EXECUTE
    policy.record_outcome(tool_name="weather_primary", arguments={"city": "成都"}, status="timeout")

    # 首次短暂超时 -> 允许合理重试（不误拦！）
    retry_dec = policy.decide(tool_name="weather_primary", arguments={"city": "成都"})
    assert retry_dec.action == DECISION_RETRY_READ
    assert policy.metrics["valid_retries"] == 1
    policy.record_outcome(tool_name="weather_primary", arguments={"city": "成都"}, status="timeout")

    # 连续超时超过上限 -> 停止重复调用并提示已授权替代工具
    stop_dec = policy.decide(tool_name="weather_primary", arguments={"city": "成都"})
    assert stop_dec.action == DECISION_BLOCK_REPEAT
    assert stop_dec.fallback_tool == "weather_backup"


def test_s1_never_auto_retries_missing_args_unauthorized_or_cancelled():
    policy = S1ExecutionPolicy(max_tool_calls=5)

    assert policy.decide(tool_name="weather", arguments={}, missing_args=["city"]).action == DECISION_CLARIFY
    assert policy.decide(tool_name="admin_drop", arguments={}, authorized=False).action == DECISION_DENY
    assert policy.decide(tool_name="read_report", arguments={"month": "11"}, cancelled=True).action == DECISION_STOP_CANCELLED
    assert policy.metrics["valid_retries"] == 0


def test_s1_write_timeout_reconciles_receipt_before_forbidding_replay_and_blocks_proselike_close():
    policy = S1ExecutionPolicy(max_tool_calls=5, write_tools={"publish_report"})

    # 写操作状态未明 + 无法核实 -> needs_verification，禁止重放
    d_unverified = policy.decide(
        tool_name="publish_report",
        arguments={"target": "finance"},
        receipt_status="prepared",
        verify_receipt_fn=lambda: None,
    )
    assert d_unverified.action == DECISION_NEEDS_VERIFICATION
    assert policy.metrics["duplicate_side_effects"] == 0

    # 写操作状态未明 + 核实已生效 -> 复用结果，禁止重复写入
    d_verified = policy.decide(
        tool_name="publish_report",
        arguments={"target": "finance"},
        receipt_status="prepared",
        verify_receipt_fn=lambda: True,
    )
    assert d_verified.action == DECISION_REUSE_EVIDENCE

    # 缺少证据时拒绝仅靠模型文字关闭任务
    ok, reason = policy.can_close_task(required_evidence_count=2, collected_evidence_refs=["ev-1"])
    assert ok is False
    assert "S6" in reason
