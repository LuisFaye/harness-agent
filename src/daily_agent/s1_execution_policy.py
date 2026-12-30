"""S1 执行控制与恢复决策策略（阶段 2.5）。

把原先“同参数一律禁止”细化为按操作类型（read/write）、上次结果、输入版本与预算综合判断：
1. 同参数读操作已成功且输入版本未变 -> 优先回读现有证据（显式实时刷新除外）；
2. 读操作短暂超时 -> 在总预算内有限重试（单列为 valid_retries，不误拦合理重试）；
3. 缺参、权限不足、用户取消 -> 立即进入追问/拒绝/停止，绝不自动重试；
4. 写操作超时或重启后状态不明 -> 先核实回执，未核实前禁止重放，进入 needs_verification；
5. 模型声称完成但缺少证据 -> 拒绝仅凭文本关闭，转交 S6 验收清单。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Callable

DECISION_EXECUTE = "execute"
DECISION_REUSE_EVIDENCE = "reuse_evidence"
DECISION_RETRY_READ = "retry_read"
DECISION_BLOCK_REPEAT = "block_repeat"
DECISION_CLARIFY = "clarify"
DECISION_DENY = "deny"
DECISION_STOP_CANCELLED = "stop_cancelled"
DECISION_STOP_BUDGET = "stop_budget"
DECISION_NEEDS_VERIFICATION = "needs_verification"


@dataclass(frozen=True)
class CallHistoryEntry:
    signature: str
    tool_name: str
    operation_type: str  # read | write
    input_version: str
    status: str  # success | timeout | error | missing_args | unauthorized | unknown_after_crash
    result_summary: str = ""
    evidence_ref: str | None = None
    attempts: int = 1


@dataclass(frozen=True)
class ExecutionDecision:
    action: str
    reason: str
    reuse_payload: str | None = None
    fallback_tool: str | None = None
    remaining_budget: int = 0


class S1ExecutionPolicy:
    """可独立测试、也可接入 AgentLoopControl 的 S1 执行与恢复决策器。"""

    def __init__(
        self,
        *,
        max_tool_calls: int = 8,
        max_transient_retries: int = 1,
        write_tools: set[str] | None = None,
        fallback_tools: dict[str, str] | None = None,
    ) -> None:
        self.max_tool_calls = max(1, int(max_tool_calls))
        self.max_transient_retries = max(0, int(max_transient_retries))
        self.write_tools = set(write_tools or set())
        self.fallback_tools = dict(fallback_tools or {})
        self.history: dict[str, CallHistoryEntry] = {}
        self.metrics: dict[str, int] = {
            "requested_calls": 0,
            "executed_calls": 0,
            "blocked_calls": 0,
            "reused_evidence_calls": 0,
            "valid_retries": 0,
            "duplicate_side_effects": 0,
            "needs_verification_stops": 0,
        }
        self.decision_log: list[dict[str, Any]] = []

    def decide(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        operation_type: str | None = None,
        input_version: str = "v1",
        force_refresh: bool = False,
        authorized: bool = True,
        missing_args: list[str] | None = None,
        cancelled: bool = False,
        receipt_status: str | None = None,
        verify_receipt_fn: Callable[[], bool | None] | None = None,
    ) -> ExecutionDecision:
        self.metrics["requested_calls"] += 1
        op_type = operation_type or ("write" if tool_name in self.write_tools else "read")
        sig = _make_signature(tool_name, arguments)
        remaining = max(0, self.max_tool_calls - self.metrics["executed_calls"])

        # 1) 取消、缺参、权限不足：不交给自动重试
        if cancelled:
            return self._record(tool_name, sig, ExecutionDecision(DECISION_STOP_CANCELLED, "任务已取消，停止新调用", remaining_budget=remaining))
        if not authorized:
            self.metrics["blocked_calls"] += 1
            return self._record(tool_name, sig, ExecutionDecision(DECISION_DENY, f"权限不足，拒绝调用 {tool_name}", remaining_budget=remaining))
        if missing_args:
            self.metrics["blocked_calls"] += 1
            return self._record(
                tool_name,
                sig,
                ExecutionDecision(DECISION_CLARIFY, f"缺少必需参数：{', '.join(missing_args)}", remaining_budget=remaining),
            )

        prev = self.history.get(sig)

        # 2) 写操作防重与回执核实
        if op_type == "write":
            if receipt_status == "committed" or (prev is not None and prev.status == "success"):
                self.metrics["blocked_calls"] += 1
                return self._record(
                    tool_name,
                    sig,
                    ExecutionDecision(
                        DECISION_BLOCK_REPEAT,
                        "该写操作已提交完成，禁止重复执行副作用。",
                        reuse_payload=prev.result_summary if prev else None,
                        remaining_budget=remaining,
                    ),
                )
            if receipt_status in {"prepared", "unverified"} or (prev is not None and prev.status in {"timeout", "unknown_after_crash"}):
                verified = verify_receipt_fn() if verify_receipt_fn else None
                if verified is True:
                    self.metrics["reused_evidence_calls"] += 1
                    return self._record(
                        tool_name,
                        sig,
                        ExecutionDecision(
                            DECISION_REUSE_EVIDENCE,
                            "写操作经回执与目标核实已生效，直接复用结果，避免重复写入。",
                            reuse_payload=prev.result_summary if prev else "已核实写操作完成",
                            remaining_budget=remaining,
                        ),
                    )
                self.metrics["needs_verification_stops"] += 1
                self.metrics["blocked_calls"] += 1
                return self._record(
                    tool_name,
                    sig,
                    ExecutionDecision(
                        DECISION_NEEDS_VERIFICATION,
                        "写操作超时或重启后状态未核实，禁止重放，请人工核实。",
                        remaining_budget=remaining,
                    ),
                )

        # 3) 读操作同参数处理：复用证据 vs 短暂超时有限重试 vs 阻塞重复
        if op_type == "read" and prev is not None:
            if prev.status == "success" and prev.input_version == input_version and not force_refresh:
                self.metrics["reused_evidence_calls"] += 1
                return self._record(
                    tool_name,
                    sig,
                    ExecutionDecision(
                        DECISION_REUSE_EVIDENCE,
                        f"相同参数读操作已成功且输入版本（{input_version}）未变，复用既有证据。",
                        reuse_payload=prev.result_summary,
                        remaining_budget=remaining,
                    ),
                )
            if prev.status == "timeout":
                if prev.attempts <= self.max_transient_retries and remaining > 0:
                    self.metrics["valid_retries"] += 1
                    return self._record(
                        tool_name,
                        sig,
                        ExecutionDecision(
                            DECISION_RETRY_READ,
                            f"读操作上次短暂超时，在预算内执行第 {prev.attempts} 次合理重试。",
                            remaining_budget=remaining,
                        ),
                    )
                self.metrics["blocked_calls"] += 1
                return self._record(
                    tool_name,
                    sig,
                    ExecutionDecision(
                        DECISION_BLOCK_REPEAT,
                        "读操作连续超时达到重试上限，停止重复调用并建议改用替代工具或停止。",
                        fallback_tool=self.fallback_tools.get(tool_name),
                        remaining_budget=remaining,
                    ),
                )
            if prev.status == "error" and prev.input_version == input_version:
                self.metrics["blocked_calls"] += 1
                return self._record(
                    tool_name,
                    sig,
                    ExecutionDecision(
                        DECISION_BLOCK_REPEAT,
                        "相同参数读操作已确定失败且输入未变，拦截重复空转。",
                        fallback_tool=self.fallback_tools.get(tool_name),
                        remaining_budget=remaining,
                    ),
                )

        if remaining <= 0:
            self.metrics["blocked_calls"] += 1
            return self._record(tool_name, sig, ExecutionDecision(DECISION_STOP_BUDGET, "工具调用总预算已耗尽", remaining_budget=0))

        return self._record(tool_name, sig, ExecutionDecision(DECISION_EXECUTE, "允许执行工具调用", remaining_budget=remaining - 1))

    def record_outcome(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        operation_type: str | None = None,
        input_version: str = "v1",
        status: str,
        result_summary: str = "",
        evidence_ref: str | None = None,
    ) -> None:
        op_type = operation_type or ("write" if tool_name in self.write_tools else "read")
        sig = _make_signature(tool_name, arguments)
        prev = self.history.get(sig)
        self.metrics["executed_calls"] += 1
        if op_type == "write" and prev is not None and prev.status == "success" and status == "success":
            self.metrics["duplicate_side_effects"] += 1
        self.history[sig] = CallHistoryEntry(
            signature=sig,
            tool_name=tool_name,
            operation_type=op_type,
            input_version=input_version,
            status=status,
            result_summary=result_summary,
            evidence_ref=evidence_ref,
            attempts=(prev.attempts + 1) if prev else 1,
        )

    def can_close_task(
        self,
        *,
        required_evidence_count: int,
        collected_evidence_refs: list[str],
    ) -> tuple[bool, str]:
        """模型声称完成但缺少必需证据时，拒绝仅靠文字关闭任务（转交 S6 验收）。"""
        if len(collected_evidence_refs) < max(0, int(required_evidence_count)):
            return (
                False,
                f"缺少必要验收证据（已有 {len(collected_evidence_refs)} 项，要求 {required_evidence_count} 项），转交 S6 验收清单核查。",
            )
        return True, "证据齐备"

    def _record(self, tool_name: str, sig: str, decision: ExecutionDecision) -> ExecutionDecision:
        self.decision_log.append(
            {
                "tool": tool_name,
                "signature": sig,
                "action": decision.action,
                "reason": decision.reason,
                "fallback_tool": decision.fallback_tool,
                "remaining_budget": decision.remaining_budget,
            }
        )
        return decision


def _make_signature(tool_name: str, arguments: dict[str, Any]) -> str:
    try:
        serialized = json.dumps(arguments or {}, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        serialized = repr(arguments)
    return f"{tool_name}:{serialized}"
