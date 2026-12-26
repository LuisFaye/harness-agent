"""阶段 2.1 任务与运行分离的数据模型（Task / Step / Attempt / Receipt / Instruction）。

设计约定：
- 现有 run_id 继续代表单次执行运行；新增跨运行不变的 task_id；
- 明确区分支撑中断续跑的任务状态，并保留向旧 run 状态的兼容映射；
- 写操作在执行前先登记 OperationReceipt，恢复前先核实回执与目标状态，绝不盲目重放。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

TASK_STATUS_QUEUED = "queued"
TASK_STATUS_RUNNING = "running"
TASK_STATUS_WAITING_INPUT = "waiting_input"
TASK_STATUS_WAITING_CONFIRMATION = "waiting_confirmation"
TASK_STATUS_PAUSED = "paused"
TASK_STATUS_NEEDS_VERIFICATION = "needs_verification"
TASK_STATUS_COMPLETED = "completed"
TASK_STATUS_FAILED = "failed"
TASK_STATUS_CANCELLED = "cancelled"

TASK_TERMINAL_STATUSES = frozenset(
    {
        TASK_STATUS_COMPLETED,
        TASK_STATUS_FAILED,
        TASK_STATUS_CANCELLED,
    }
)

STEP_STATUS_PENDING = "pending"
STEP_STATUS_RUNNING = "running"
STEP_STATUS_COMPLETED = "completed"
STEP_STATUS_FAILED = "failed"
STEP_STATUS_SKIPPED = "skipped"
STEP_STATUS_INVALIDATED = "invalidated"
STEP_STATUS_NEEDS_VERIFICATION = "needs_verification"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def map_task_status_to_legacy_run_status(task_status: str) -> str:
    return {
        TASK_STATUS_QUEUED: "queued",
        TASK_STATUS_RUNNING: "running",
        TASK_STATUS_WAITING_INPUT: "needs_input",
        TASK_STATUS_WAITING_CONFIRMATION: "needs_confirmation",
        TASK_STATUS_PAUSED: "needs_confirmation",
        TASK_STATUS_NEEDS_VERIFICATION: "needs_input",
        TASK_STATUS_COMPLETED: "success",
        TASK_STATUS_FAILED: "error",
        TASK_STATUS_CANCELLED: "cancelled",
    }.get(task_status, "error")


@dataclass
class TaskBudget:
    max_tool_calls: int = 12
    max_duration_seconds: int = 180
    max_replans: int = 2
    used_tool_calls: int = 0
    used_replans: int = 0
    used_tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "TaskBudget":
        data = raw or {}
        return cls(
            max_tool_calls=int(data.get("max_tool_calls", 12)),
            max_duration_seconds=int(data.get("max_duration_seconds", 180)),
            max_replans=int(data.get("max_replans", 2)),
            used_tool_calls=int(data.get("used_tool_calls", 0)),
            used_replans=int(data.get("used_replans", 0)),
            used_tokens=int(data.get("used_tokens", 0)),
        )


@dataclass
class TaskStep:
    step_id: str
    title: str
    depends_on: list[str] = field(default_factory=list)
    status: str = STEP_STATUS_PENDING
    acceptance_criteria: list[str] = field(default_factory=list)
    input_versions: dict[str, str] = field(default_factory=dict)
    used_tool_calls: int = 0
    evidence_refs: list[str] = field(default_factory=list)
    artifact_ids: list[str] = field(default_factory=list)
    output_summary: str = ""
    output_data: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TaskStep":
        return cls(
            step_id=str(raw["step_id"]),
            title=str(raw["title"]),
            depends_on=list(raw.get("depends_on") or []),
            status=str(raw.get("status") or STEP_STATUS_PENDING),
            acceptance_criteria=list(raw.get("acceptance_criteria") or []),
            input_versions=dict(raw.get("input_versions") or {}),
            used_tool_calls=int(raw.get("used_tool_calls") or 0),
            evidence_refs=list(raw.get("evidence_refs") or []),
            artifact_ids=list(raw.get("artifact_ids") or []),
            output_summary=str(raw.get("output_summary") or ""),
            output_data=dict(raw.get("output_data") or {}),
            error_message=raw.get("error_message"),
            updated_at=str(raw.get("updated_at") or utc_now_iso()),
        )


@dataclass
class TaskAttempt:
    attempt_id: str
    run_id: str
    framework_run_id: str | None = None
    framework_version: str = "agno-2.7.3"
    step_id: str | None = None
    previous_run_id: str | None = None
    attempt_number: int = 1
    worker_id: str | None = None
    status: str = TASK_STATUS_RUNNING
    started_at: str = field(default_factory=utc_now_iso)
    finished_at: str | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TaskAttempt":
        return cls(**raw)


@dataclass
class OperationReceipt:
    receipt_id: str
    operation_id: str
    task_id: str
    step_id: str
    operation_type: str  # read | write
    target: str
    args_summary: dict[str, Any] = field(default_factory=dict)
    auth_scope: str = "user"
    before_state: str | None = None
    after_state: str | None = None
    status: str = "prepared"  # prepared | committed | unverified | failed
    result_id: str | None = None
    artifact_sha256: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OperationReceipt":
        return cls(**raw)


@dataclass
class TaskInstruction:
    instruction_id: str
    client_request_id: str
    kind: str  # amend | queue | stop_and_adjust | retry_step | regenerate | confirm | cancel
    content: str
    plan_version: int = 1
    applied_at_step: str | None = None
    status: str = "pending"  # pending | applied | cancelled
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TaskInstruction":
        return cls(**raw)


@dataclass
class ConfirmationTicket:
    confirmation_id: str
    step_id: str
    target: str
    args_hash: str
    auth_scope: str
    summary: str
    status: str = "pending"  # pending | confirmed | rejected | invalidated
    consumed_at: str | None = None
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ConfirmationTicket":
        return cls(**raw)


@dataclass
class TaskRecord:
    task_id: str
    user_id: str
    session_id: str
    original_goal: str
    project_id: str | None = None
    active_requirements: list[str] = field(default_factory=list)
    plan_version: int = 1
    plan_change_notes: list[str] = field(default_factory=list)
    status: str = TASK_STATUS_QUEUED
    budget: TaskBudget = field(default_factory=TaskBudget)
    client_request_id: str | None = None
    request_fingerprint: str | None = None
    parent_task_id: str | None = None
    steps: list[TaskStep] = field(default_factory=list)
    attempts: list[TaskAttempt] = field(default_factory=list)
    receipts: list[OperationReceipt] = field(default_factory=list)
    instructions: list[TaskInstruction] = field(default_factory=list)
    confirmations: list[ConfirmationTicket] = field(default_factory=list)
    blocker: str | None = None
    next_action: str | None = None
    cancel_requested: bool = False
    lease_owner: str | None = None
    lease_token: int = 0
    version: int = 1
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "original_goal": self.original_goal,
            "active_requirements": list(self.active_requirements),
            "plan_version": self.plan_version,
            "plan_change_notes": list(self.plan_change_notes),
            "status": self.status,
            "legacy_run_status": map_task_status_to_legacy_run_status(self.status),
            "budget": self.budget.to_dict(),
            "client_request_id": self.client_request_id,
            "request_fingerprint": self.request_fingerprint,
            "parent_task_id": self.parent_task_id,
            "steps": [s.to_dict() for s in self.steps],
            "attempts": [a.to_dict() for a in self.attempts],
            "receipts": [r.to_dict() for r in self.receipts],
            "instructions": [i.to_dict() for i in self.instructions],
            "confirmations": [c.to_dict() for c in self.confirmations],
            "blocker": self.blocker,
            "next_action": self.next_action,
            "cancel_requested": self.cancel_requested,
            "lease_owner": self.lease_owner,
            "lease_token": self.lease_token,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TaskRecord":
        return cls(
            task_id=str(raw["task_id"]),
            user_id=str(raw["user_id"]),
            session_id=str(raw["session_id"]),
            project_id=raw.get("project_id"),
            original_goal=str(raw["original_goal"]),
            active_requirements=list(raw.get("active_requirements") or []),
            plan_version=int(raw.get("plan_version") or 1),
            plan_change_notes=list(raw.get("plan_change_notes") or []),
            status=str(raw.get("status") or TASK_STATUS_QUEUED),
            budget=TaskBudget.from_dict(raw.get("budget")),
            client_request_id=raw.get("client_request_id"),
            request_fingerprint=raw.get("request_fingerprint"),
            parent_task_id=raw.get("parent_task_id"),
            steps=[TaskStep.from_dict(s) for s in (raw.get("steps") or [])],
            attempts=[TaskAttempt.from_dict(a) for a in (raw.get("attempts") or [])],
            receipts=[OperationReceipt.from_dict(r) for r in (raw.get("receipts") or [])],
            instructions=[TaskInstruction.from_dict(i) for i in (raw.get("instructions") or [])],
            confirmations=[ConfirmationTicket.from_dict(c) for c in (raw.get("confirmations") or [])],
            blocker=raw.get("blocker"),
            next_action=raw.get("next_action"),
            cancel_requested=bool(raw.get("cancel_requested", False)),
            lease_owner=raw.get("lease_owner"),
            lease_token=int(raw.get("lease_token") or 0),
            version=int(raw.get("version") or 1),
            created_at=str(raw.get("created_at") or utc_now_iso()),
            updated_at=str(raw.get("updated_at") or utc_now_iso()),
        )
