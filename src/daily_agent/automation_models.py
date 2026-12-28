"""阶段 3 通用自动化数据模型：任务模板、时间/事件触发计划、执行记录与站内通知。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

TRIGGER_ONCE = "once"
TRIGGER_DAILY = "daily"
TRIGGER_WEEKDAYS = "weekdays"
TRIGGER_WEEKLY = "weekly"
TRIGGER_MONTHLY = "monthly"
TRIGGER_EVENT = "event"

PLAN_STATUS_DISABLED = "disabled"
PLAN_STATUS_ENABLED = "enabled"
PLAN_STATUS_PAUSED = "paused"

CATCHUP_LATEST_ONLY = "latest_only"
CATCHUP_SKIP = "skip"

NOTIFY_ALWAYS = "always"
NOTIFY_CHANGE_ONLY = "change_only"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ScheduleRule:
    """结构化触发规则（不使用晦涩 Cron，面向用户时区显式计算）。"""

    kind: str = TRIGGER_DAILY  # once | daily | weekdays | weekly | monthly | event
    timezone: str = "Asia/Shanghai"
    hour: int = 9
    minute: int = 0
    weekday: int | None = None  # 0=Mon .. 6=Sun（weekly 使用）
    day_of_month: int | None = None  # 1..31（monthly 使用）
    run_at_local: str | None = None  # ISO local datetime（once 使用，如 2026-12-30T18:00:00）
    event_type: str | None = None  # file_uploaded | webhook（event 使用）
    catchup_policy: str = CATCHUP_LATEST_ONLY  # latest_only | skip

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ScheduleRule":
        data = raw or {}
        return cls(
            kind=str(data.get("kind") or TRIGGER_DAILY),
            timezone=str(data.get("timezone") or "Asia/Shanghai"),
            hour=int(data.get("hour", 9)),
            minute=int(data.get("minute", 0)),
            weekday=(int(data["weekday"]) if data.get("weekday") is not None else None),
            day_of_month=(int(data["day_of_month"]) if data.get("day_of_month") is not None else None),
            run_at_local=(str(data["run_at_local"]) if data.get("run_at_local") else None),
            event_type=(str(data["event_type"]) if data.get("event_type") else None),
            catchup_policy=str(data.get("catchup_policy") or CATCHUP_LATEST_ONLY),
        )


@dataclass
class AutomationTemplate:
    """通用任务模板：保存目标、输入来源、验收项、允许工具与预算，不拷贝创建时临时授权。"""

    template_id: str
    name: str
    goal: str
    input_sources: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    required_permissions: list[str] = field(default_factory=list)
    max_tool_calls: int = 12
    output_location: str = "artifacts"
    requires_confirmation: bool = False
    operation_type: str = "read"  # read | write
    expects_artifact: bool = False
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "AutomationTemplate":
        data = raw or {}
        op_type = str(data.get("operation_type") or "read").strip().lower()
        if op_type not in {"read", "write"}:
            op_type = "read"
        return cls(
            template_id=str(data.get("template_id") or "custom"),
            name=str(data.get("name") or "通用自动化模板"),
            goal=str(data.get("goal") or ""),
            input_sources=list(data.get("input_sources") or []),
            acceptance_criteria=list(data.get("acceptance_criteria") or []),
            allowed_tools=list(data.get("allowed_tools") or []),
            required_permissions=list(data.get("required_permissions") or []),
            max_tool_calls=int(data.get("max_tool_calls", 12)),
            output_location=str(data.get("output_location") or "artifacts"),
            requires_confirmation=bool(data.get("requires_confirmation", False)),
            operation_type=op_type,
            expects_artifact=bool(data.get("expects_artifact", False)),
            version=int(data.get("version", 1)),
        )


@dataclass
class AutomationDelivery:
    """单次触发与交付记录（按 plan_id + trigger_key 去重）。"""

    delivery_id: str
    plan_id: str
    trigger_key: str  # 定时: scheduled_for_utc；事件: event:<event_id>；手动: manual:<uuid>
    trigger_source: str  # schedule | catchup | manual | event
    scheduled_for_utc: str | None
    task_id: str | None = None
    confirmation_id: str | None = None
    status: str = "queued"  # queued | running | completed | waiting_confirmation | needs_verification | failed | denied
    summary: str = ""
    error_message: str | None = None
    artifact_id: str | None = None
    result_fingerprint: str | None = None
    diff_summary: str | None = None
    notified: bool = False
    result_verification: str = "verified"  # verified | unverified_legacy | not_applicable
    created_at: str = field(default_factory=utc_now_iso)
    finished_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AutomationDelivery":
        data = dict(raw)
        if "result_verification" not in data:
            # 历史模拟结果不删除，统一标记为“历史结果未核实”避免计入已核实完成率（R01）
            data["result_verification"] = (
                "unverified_legacy" if data.get("status") == "completed" else "not_applicable"
            )
        return cls(**data)


@dataclass
class AutomationPlan:
    """通用自动化计划（默认停用或经用户确认后启用）。"""

    plan_id: str
    user_id: str
    name: str
    template: AutomationTemplate
    rule: ScheduleRule
    project_id: str | None = None
    status: str = PLAN_STATUS_DISABLED  # disabled | enabled | paused
    notify_policy: str = NOTIFY_ALWAYS  # always | change_only
    next_run_at_utc: str | None = None
    last_scheduled_utc: str | None = None
    last_delivery_id: str | None = None
    last_artifact_id: str | None = None
    last_result_fingerprint: str | None = None
    last_result_summary: str | None = None
    last_error: str | None = None
    deliveries: list[AutomationDelivery] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "user_id": self.user_id,
            "name": self.name,
            "project_id": self.project_id,
            "template": self.template.to_dict(),
            "rule": self.rule.to_dict(),
            "status": self.status,
            "notify_policy": self.notify_policy,
            "next_run_at_utc": self.next_run_at_utc,
            "last_scheduled_utc": self.last_scheduled_utc,
            "last_delivery_id": self.last_delivery_id,
            "last_artifact_id": self.last_artifact_id,
            "last_result_fingerprint": self.last_result_fingerprint,
            "last_result_summary": self.last_result_summary,
            "last_error": self.last_error,
            "deliveries": [d.to_dict() for d in self.deliveries],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AutomationPlan":
        return cls(
            plan_id=str(raw["plan_id"]),
            user_id=str(raw["user_id"]),
            name=str(raw["name"]),
            project_id=raw.get("project_id"),
            template=AutomationTemplate.from_dict(raw.get("template")),
            rule=ScheduleRule.from_dict(raw.get("rule")),
            status=str(raw.get("status") or PLAN_STATUS_DISABLED),
            notify_policy=str(raw.get("notify_policy") or NOTIFY_ALWAYS),
            next_run_at_utc=raw.get("next_run_at_utc"),
            last_scheduled_utc=raw.get("last_scheduled_utc"),
            last_delivery_id=raw.get("last_delivery_id"),
            last_artifact_id=raw.get("last_artifact_id"),
            last_result_fingerprint=raw.get("last_result_fingerprint"),
            last_result_summary=raw.get("last_result_summary"),
            last_error=raw.get("last_error"),
            deliveries=[AutomationDelivery.from_dict(d) for d in (raw.get("deliveries") or [])],
            created_at=str(raw.get("created_at") or utc_now_iso()),
            updated_at=str(raw.get("updated_at") or utc_now_iso()),
        )


@dataclass
class AutomationNotification:
    """站内通知中心条目：可定位本次与上次结果、历史差异及失败原因，打开附件前必须复检权限。"""

    notification_id: str
    user_id: str
    plan_id: str
    plan_name: str
    delivery_id: str
    task_id: str | None
    status: str  # completed | failed | waiting_confirmation | denied
    title: str
    summary: str
    diff_summary: str | None = None
    error_message: str | None = None
    current_artifact_id: str | None = None
    previous_artifact_id: str | None = None
    read: bool = False
    result_verification: str = "verified"  # verified | unverified_legacy | not_applicable
    result_verification_label: str | None = None
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AutomationNotification":
        data = dict(raw)
        if "result_verification" not in data:
            is_legacy_completed = data.get("status") == "completed"
            data["result_verification"] = "unverified_legacy" if is_legacy_completed else "not_applicable"
            if is_legacy_completed and not data.get("result_verification_label"):
                data["result_verification_label"] = "历史结果未核实"
        return cls(**data)
