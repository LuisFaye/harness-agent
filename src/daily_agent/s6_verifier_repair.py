"""S6 任务结果独立验证与有限局部修复（阶段 2.6，覆盖 B8、B9）。

核心设计：
1. 按输入覆盖、权限、外部回执、产物可重开性、必需列与独立数值复核逐项验收；
2. 判定结果严格分为四类：passed / repairable / needs_user_decision / unverifiable；
   - 权限不足（needs_user_decision）与外部写入无法核实（unverifiable）绝不自动重试；
3. 可修复失败仅重做受影响步骤及下游（例如缺列只重建表格，漏读第 21 表则补读+复算+重建），
   保留修复前后两版产物与复验依据；
4. 每任务最多自动修复 2 次（计入总调整预算），连续相同失败且无新进展时提前停止，
   每次修复后均复验全部必做项。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import io
from typing import Any, Callable

from openpyxl import load_workbook

from daily_agent.artifact_validate import inspect_artifact_bytes

OUTCOME_PASSED = "passed"
OUTCOME_REPAIRABLE = "repairable"
OUTCOME_NEEDS_USER = "needs_user_decision"
OUTCOME_UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class VerificationCheck:
    name: str
    outcome: str  # passed | repairable | needs_user_decision | unverifiable
    detail: str
    repair_steps: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VerificationResult:
    overall_outcome: str  # passed | repairable | needs_user_decision | unverifiable
    checks: tuple[VerificationCheck, ...]
    repair_steps: tuple[str, ...]
    failure_signature: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_outcome": self.overall_outcome,
            "checks": [c.to_dict() for c in self.checks],
            "repair_steps": list(self.repair_steps),
            "failure_signature": self.failure_signature,
        }


@dataclass
class DeliverableSnapshot:
    version: int
    excel_bytes: bytes
    filename: str
    total_sheets: int
    read_sheets: list[str]
    unread_sheets: list[str]
    computed_total: float
    expected_total: float | None = None
    required_headers: list[str] = field(default_factory=list)
    permission_missing: str | None = None
    unverifiable_external_write: str | None = None
    conclusions: list[str] = field(default_factory=list)
    required_conclusions: int = 0


@dataclass
class RepairRunReport:
    final_status: str  # completed | incomplete | needs_user_decision | unverifiable
    passed: bool
    repair_attempts: int
    stopped_reason: str
    executed_repair_steps: list[str]
    versions: list[dict[str, Any]]
    final_verification: VerificationResult


def verify_deliverable_snapshot(snapshot: DeliverableSnapshot) -> VerificationResult:
    """独立验收：按权限 -> 外部回执 -> 输入覆盖 -> 产物重开与列 -> 独立数值复核顺序全量检查。"""
    checks: list[VerificationCheck] = []

    # 1) 权限检查：缺失权限绝不自动重试
    if snapshot.permission_missing:
        checks.append(
            VerificationCheck(
                name="权限校验",
                outcome=OUTCOME_NEEDS_USER,
                detail=f"缺少必要权限：{snapshot.permission_missing}",
            )
        )
    else:
        checks.append(VerificationCheck(name="权限校验", outcome=OUTCOME_PASSED, detail="权限满足要求"))

    # 2) 外部写回执状态：状态未明绝不自动重放
    if snapshot.unverifiable_external_write:
        checks.append(
            VerificationCheck(
                name="外部写操作核实",
                outcome=OUTCOME_UNVERIFIABLE,
                detail=f"外部写操作状态不明：{snapshot.unverifiable_external_write}",
            )
        )
    else:
        checks.append(VerificationCheck(name="外部写操作核实", outcome=OUTCOME_PASSED, detail="无未核实外部写入"))

    # 3) 输入覆盖检查：发现漏读工作表（如第 21 表未读）-> 可修复：补读缺失表 + 复算 + 重建表
    if snapshot.unread_sheets:
        checks.append(
            VerificationCheck(
                name="输入工作表覆盖",
                outcome=OUTCOME_REPAIRABLE,
                detail=f"已读 {len(snapshot.read_sheets)}/{snapshot.total_sheets} 表，遗漏：{', '.join(snapshot.unread_sheets)}",
                repair_steps=("read_missing_sheets", "recompute_total", "rebuild_excel"),
            )
        )
    else:
        checks.append(
            VerificationCheck(
                name="输入工作表覆盖",
                outcome=OUTCOME_PASSED,
                detail=f"已完整读取全部 {snapshot.total_sheets} 个工作表",
            )
        )

    # 4) 产物重开与必需表头检查（仅缺列时只重做 rebuild_excel，绝不重读原表）
    art_rep = inspect_artifact_bytes(
        snapshot.excel_bytes,
        suffix=".xlsx",
        filename=snapshot.filename,
        max_bytes=10 * 1024 * 1024,
        requirements={"required_headers": snapshot.required_headers} if snapshot.required_headers else None,
    )
    if art_rep.openable != "passed" or art_rep.content_check != "passed":
        checks.append(
            VerificationCheck(
                name="产物重开与列结构",
                outcome=OUTCOME_REPAIRABLE,
                detail="；".join(art_rep.diagnostics) or "产物重开或必需列检查未通过",
                repair_steps=("rebuild_excel",),
            )
        )
    else:
        checks.append(
            VerificationCheck(
                name="产物重开与列结构",
                outcome=OUTCOME_PASSED,
                detail=f"Excel 可正常打开且包含必需列（layout_check={art_rep.layout_check}）",
            )
        )

    # 5) 独立数值复核（若提供标准合计）
    if snapshot.expected_total is not None and abs(snapshot.computed_total - snapshot.expected_total) > 0.01:
        checks.append(
            VerificationCheck(
                name="独立合计复核",
                outcome=OUTCOME_REPAIRABLE,
                detail=f"汇总合计 {snapshot.computed_total:.2f} 与独立核算 {snapshot.expected_total:.2f} 不一致",
                repair_steps=("recompute_total", "rebuild_excel"),
            )
        )
    else:
        checks.append(VerificationCheck(name="独立合计复核", outcome=OUTCOME_PASSED, detail="合计数值一致"))

    # 6) 结论数量核查
    if snapshot.required_conclusions > 0 and len(snapshot.conclusions) < snapshot.required_conclusions:
        checks.append(
            VerificationCheck(
                name="结论完整性",
                outcome=OUTCOME_REPAIRABLE,
                detail=f"结论不足：{len(snapshot.conclusions)}/{snapshot.required_conclusions}",
                repair_steps=("regenerate_conclusions",),
            )
        )

    # 汇总总体判定：needs_user > unverifiable > repairable > passed
    outcomes = {c.outcome for c in checks}
    if OUTCOME_NEEDS_USER in outcomes:
        overall = OUTCOME_NEEDS_USER
    elif OUTCOME_UNVERIFIABLE in outcomes:
        overall = OUTCOME_UNVERIFIABLE
    elif OUTCOME_REPAIRABLE in outcomes:
        overall = OUTCOME_REPAIRABLE
    else:
        overall = OUTCOME_PASSED

    ordered_repair_steps: list[str] = []
    if overall == OUTCOME_REPAIRABLE:
        for check in checks:
            if check.outcome == OUTCOME_REPAIRABLE:
                for step in check.repair_steps:
                    if step not in ordered_repair_steps:
                        ordered_repair_steps.append(step)

    sig = "|".join(f"{c.name}:{c.outcome}:{c.detail}" for c in checks if c.outcome != OUTCOME_PASSED)
    return VerificationResult(
        overall_outcome=overall,
        checks=tuple(checks),
        repair_steps=tuple(ordered_repair_steps),
        failure_signature=sig,
    )


def run_verify_and_repair(
    *,
    initial_snapshot: DeliverableSnapshot,
    repair_fn: Callable[[DeliverableSnapshot, tuple[str, ...]], DeliverableSnapshot],
    max_repairs: int = 2,
    enable_repair: bool = True,
) -> RepairRunReport:
    """执行独立验收 + 受控局部修复，保留各版产物与验证证据，无进展或达上限即停（B8/B9）。"""
    current = initial_snapshot
    versions: list[dict[str, Any]] = []
    executed_repair_steps: list[str] = []
    prev_failure_sig: str | None = None
    repairs_done = 0

    while True:
        verification = verify_deliverable_snapshot(current)
        versions.append(
            {
                "version": current.version,
                "filename": current.filename,
                "computed_total": current.computed_total,
                "read_sheets_count": len(current.read_sheets),
                "unread_sheets": list(current.unread_sheets),
                "verification": verification.to_dict(),
            }
        )

        if verification.overall_outcome == OUTCOME_PASSED:
            return RepairRunReport(
                final_status="completed",
                passed=True,
                repair_attempts=repairs_done,
                stopped_reason="全部必做项复验通过",
                executed_repair_steps=executed_repair_steps,
                versions=versions,
                final_verification=verification,
            )

        if verification.overall_outcome == OUTCOME_NEEDS_USER:
            return RepairRunReport(
                final_status="needs_user_decision",
                passed=False,
                repair_attempts=repairs_done,
                stopped_reason="存在权限不足或需用户决策事项，禁止自动重试",
                executed_repair_steps=executed_repair_steps,
                versions=versions,
                final_verification=verification,
            )

        if verification.overall_outcome == OUTCOME_UNVERIFIABLE:
            return RepairRunReport(
                final_status="unverifiable",
                passed=False,
                repair_attempts=repairs_done,
                stopped_reason="存在无法核实的外部写操作，已暂停并禁止自动重试",
                executed_repair_steps=executed_repair_steps,
                versions=versions,
                final_verification=verification,
            )

        if not enable_repair:
            return RepairRunReport(
                final_status="incomplete",
                passed=False,
                repair_attempts=0,
                stopped_reason="仅验收模式（未开启自动修复）",
                executed_repair_steps=[],
                versions=versions,
                final_verification=verification,
            )

        # B9: 连续相同失败且没有新进展 -> 提前停止，避免无意义消耗预算
        if prev_failure_sig is not None and verification.failure_signature == prev_failure_sig:
            return RepairRunReport(
                final_status="incomplete",
                passed=False,
                repair_attempts=repairs_done,
                stopped_reason="连续两次出现相同校验失败且无新进展，已提前停止修复",
                executed_repair_steps=executed_repair_steps,
                versions=versions,
                final_verification=verification,
            )

        if repairs_done >= max_repairs:
            return RepairRunReport(
                final_status="incomplete",
                passed=False,
                repair_attempts=repairs_done,
                stopped_reason=f"已达到最大自动修复次数上限（{max_repairs} 次）",
                executed_repair_steps=executed_repair_steps,
                versions=versions,
                final_verification=verification,
            )

        prev_failure_sig = verification.failure_signature
        repairs_done += 1
        executed_repair_steps.extend(verification.repair_steps)
        current = repair_fn(current, verification.repair_steps)
