"""阶段 3 持久化自动化存储（零 DDL，fcntl 文件锁防重、漏跑仅补最近一次、事件去重与通知中心）。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import re
import threading
from typing import Any, Iterator
import uuid

from daily_agent.automation_models import (
    AutomationDelivery,
    AutomationNotification,
    AutomationPlan,
    AutomationTemplate,
    CATCHUP_LATEST_ONLY,
    NOTIFY_ALWAYS,
    PLAN_STATUS_DISABLED,
    PLAN_STATUS_ENABLED,
    PLAN_STATUS_PAUSED,
    ScheduleRule,
    TRIGGER_EVENT,
    utc_now_iso,
)
from daily_agent.automation_time import compute_next_trigger_utc, enumerate_due_triggers_utc
from daily_agent.paths import AppPaths


class AutomationStoreError(ValueError):
    """自动化存储异常。"""


class AutomationNotFoundError(AutomationStoreError):
    """计划或通知不存在或无权访问。"""


class AutomationStore:
    """支持多进程扫描防重、停机补跑策略、事件去重与站内通知的持久化存储。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or (AppPaths.discover().data_dir / "automations")).resolve()
        self.plans_dir = self.root / "plans"
        self.notifications_path = self.root / "notifications.json"
        self.dedupe_path = self.root / "trigger_dedupe.json"
        self.heartbeat_path = self.root / "scheduler_heartbeat.json"
        self.lock_path = self.root / ".automations.lock"
        self._thread_lock = threading.RLock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        self.plans_dir.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            with open(self.lock_path, "a+", encoding="utf-8") as fp:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)

    def create_plan(
        self,
        *,
        user_id: str,
        name: str,
        template: AutomationTemplate,
        rule: ScheduleRule,
        project_id: str | None = None,
        status: str = PLAN_STATUS_DISABLED,
        notify_policy: str = NOTIFY_ALWAYS,
        now_utc: datetime | None = None,
    ) -> AutomationPlan:
        """创建通用自动化计划（默认 disabled，启用时自动计算 next_run_at_utc）。"""
        now = now_utc or datetime.now(timezone.utc)
        next_run = compute_next_trigger_utc(rule, after_utc=now) if status == PLAN_STATUS_ENABLED else None
        plan = AutomationPlan(
            plan_id=f"auto-{uuid.uuid4().hex[:14]}",
            user_id=user_id,
            name=name.strip() or template.name,
            project_id=project_id,
            template=template,
            rule=rule,
            status=status,
            notify_policy=notify_policy,
            next_run_at_utc=next_run.isoformat() if next_run else None,
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        )
        with self._locked():
            self._write_plan(plan)
            return plan

    def get_plan(self, plan_id: str, *, user_id: str | None = None) -> AutomationPlan:
        with self._locked():
            plan = self._read_plan(plan_id)
            if plan is None or (user_id is not None and plan.user_id != user_id):
                raise AutomationNotFoundError("自动化计划不存在或无权访问。")
            return plan

    def list_plans(
        self,
        *,
        user_id: str | None = None,
        status: str | None = None,
    ) -> list[AutomationPlan]:
        with self._locked():
            items: list[AutomationPlan] = []
            for p in self.plans_dir.glob("*.json"):
                plan = self._read_plan_path(p)
                if plan is None:
                    continue
                if user_id is not None and plan.user_id != user_id:
                    continue
                if status is not None and plan.status != status:
                    continue
                items.append(plan)
            items.sort(key=lambda x: x.updated_at, reverse=True)
            return items

    def set_plan_status(
        self,
        plan_id: str,
        *,
        user_id: str,
        status: str,
        now_utc: datetime | None = None,
    ) -> AutomationPlan:
        if status not in {PLAN_STATUS_DISABLED, PLAN_STATUS_ENABLED, PLAN_STATUS_PAUSED}:
            raise AutomationStoreError(f"非法计划状态：{status}")
        now = now_utc or datetime.now(timezone.utc)
        with self._locked():
            plan = self._read_plan(plan_id)
            if plan is None or plan.user_id != user_id:
                raise AutomationNotFoundError("自动化计划不存在或无权访问。")
            plan.status = status
            if status == PLAN_STATUS_ENABLED:
                nxt = compute_next_trigger_utc(plan.rule, after_utc=now)
                plan.next_run_at_utc = nxt.isoformat() if nxt else None
            elif status == PLAN_STATUS_PAUSED:
                # 暂停后不再自动触发
                pass
            plan.updated_at = now.isoformat()
            self._write_plan(plan)
            return plan

    def claim_due_triggers(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> list[tuple[AutomationPlan, AutomationDelivery]]:
        """多进程安全扫描到期计划并原子领取（C2）。

        - 两个调度进程并发调用时，同一 (plan_id, scheduled_for_utc) 仅产生 1 条 delivery；
        - 停机错过多次时：catchup_policy=latest_only 仅补最近一次，skip 跳过过期项；
        - 暂停或停用的计划绝不被领取。
        """
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        claimed: list[tuple[AutomationPlan, AutomationDelivery]] = []
        with self._locked():
            dedupe = self._load_dedupe()
            for p in sorted(self.plans_dir.glob("*.json")):
                plan = self._read_plan_path(p)
                if plan is None or plan.status != PLAN_STATUS_ENABLED:
                    continue
                if plan.rule.kind == TRIGGER_EVENT or not plan.next_run_at_utc:
                    continue
                first_due = datetime.fromisoformat(plan.next_run_at_utc).astimezone(timezone.utc)
                if first_due > now:
                    continue

                due_slots = enumerate_due_triggers_utc(plan.rule, first_due_utc=first_due, now_utc=now)
                if not due_slots:
                    continue

                latest_slot = due_slots[-1]
                # 计算下一次未来触发时刻（严格晚于 now）
                future_next = compute_next_trigger_utc(plan.rule, after_utc=max(now, latest_slot))
                plan.next_run_at_utc = future_next.isoformat() if future_next else None

                # 若策略为 skip 且已过期（不是当前窗口），仅推进 next_run_at_utc
                if plan.rule.catchup_policy != CATCHUP_LATEST_ONLY and len(due_slots) > 1:
                    plan.updated_at = now.isoformat()
                    self._write_plan(plan)
                    continue

                scheduled_iso = latest_slot.isoformat()
                dedupe_key = f"sched::{plan.plan_id}::{scheduled_iso}"
                if dedupe_key in dedupe:
                    plan.updated_at = now.isoformat()
                    self._write_plan(plan)
                    continue

                delivery = AutomationDelivery(
                    delivery_id=f"dlv-{uuid.uuid4().hex[:14]}",
                    plan_id=plan.plan_id,
                    trigger_key=scheduled_iso,
                    trigger_source="catchup" if len(due_slots) > 1 else "schedule",
                    scheduled_for_utc=scheduled_iso,
                    status="queued",
                    created_at=now.isoformat(),
                )
                dedupe[dedupe_key] = delivery.delivery_id
                plan.deliveries.append(delivery)
                plan.last_scheduled_utc = scheduled_iso
                plan.last_delivery_id = delivery.delivery_id
                plan.updated_at = now.isoformat()
                self._write_plan(plan)
                claimed.append((plan, delivery))

            if claimed:
                self._save_dedupe(dedupe)
        return claimed

    def register_manual_delivery(
        self,
        plan_id: str,
        *,
        user_id: str,
        now_utc: datetime | None = None,
    ) -> tuple[AutomationPlan, AutomationDelivery]:
        """手动执行独立记账，绝不推迟或修改 next_run_at_utc（C2）。"""
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._locked():
            plan = self._read_plan(plan_id)
            if plan is None or plan.user_id != user_id:
                raise AutomationNotFoundError("自动化计划不存在或无权访问。")
            delivery = AutomationDelivery(
                delivery_id=f"dlv-{uuid.uuid4().hex[:14]}",
                plan_id=plan.plan_id,
                trigger_key=f"manual:{uuid.uuid4().hex[:10]}",
                trigger_source="manual",
                scheduled_for_utc=None,
                status="queued",
                created_at=now.isoformat(),
            )
            plan.deliveries.append(delivery)
            plan.last_delivery_id = delivery.delivery_id
            plan.updated_at = now.isoformat()
            # 刻意不修改 plan.next_run_at_utc！
            self._write_plan(plan)
            return plan, delivery

    def claim_event_trigger(
        self,
        *,
        user_id: str,
        event_type: str,
        event_id: str,
        now_utc: datetime | None = None,
    ) -> list[tuple[AutomationPlan, AutomationDelivery]]:
        """事件/Webhook 触发按 (plan_id, event_id) 严格去重（C3）。"""
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        claimed: list[tuple[AutomationPlan, AutomationDelivery]] = []
        with self._locked():
            dedupe = self._load_dedupe()
            for p in sorted(self.plans_dir.glob("*.json")):
                plan = self._read_plan_path(p)
                if plan is None or plan.user_id != user_id or plan.status != PLAN_STATUS_ENABLED:
                    continue
                if plan.rule.kind != TRIGGER_EVENT or plan.rule.event_type != event_type:
                    continue
                dedupe_key = f"event::{plan.plan_id}::{event_id}"
                if dedupe_key in dedupe:
                    continue
                delivery = AutomationDelivery(
                    delivery_id=f"dlv-{uuid.uuid4().hex[:14]}",
                    plan_id=plan.plan_id,
                    trigger_key=f"event:{event_id}",
                    trigger_source="event",
                    scheduled_for_utc=None,
                    status="queued",
                    created_at=now.isoformat(),
                )
                dedupe[dedupe_key] = delivery.delivery_id
                plan.deliveries.append(delivery)
                plan.last_delivery_id = delivery.delivery_id
                plan.updated_at = now.isoformat()
                self._write_plan(plan)
                claimed.append((plan, delivery))
            if claimed:
                self._save_dedupe(dedupe)
        return claimed

    def update_delivery_result(
        self,
        plan_id: str,
        delivery_id: str,
        *,
        status: str,
        task_id: str | None = None,
        confirmation_id: str | None = None,
        summary: str = "",
        error_message: str | None = None,
        artifact_id: str | None = None,
        result_fingerprint: str | None = None,
        diff_summary: str | None = None,
        notified: bool = False,
        result_verification: str | None = None,
        now_utc: datetime | None = None,
    ) -> AutomationPlan:
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._locked():
            plan = self._read_plan(plan_id)
            if plan is None:
                raise AutomationNotFoundError("自动化计划不存在。")
            delivery = next((d for d in plan.deliveries if d.delivery_id == delivery_id), None)
            if delivery is None:
                raise AutomationStoreError(f"投递记录 {delivery_id} 不存在。")
            delivery.status = status
            delivery.confirmation_id = confirmation_id
            if task_id is not None:
                delivery.task_id = task_id
            delivery.summary = summary
            delivery.error_message = error_message
            delivery.artifact_id = artifact_id
            delivery.result_fingerprint = result_fingerprint
            delivery.diff_summary = diff_summary
            delivery.notified = notified
            if result_verification is not None:
                delivery.result_verification = result_verification
            else:
                delivery.result_verification = "verified" if status == "completed" else "not_applicable"
            delivery.finished_at = now.isoformat()

            if status == "completed":
                plan.last_error = None
                if artifact_id:
                    plan.last_artifact_id = artifact_id
                if result_fingerprint:
                    plan.last_result_fingerprint = result_fingerprint
                plan.last_result_summary = summary
            elif status in {"failed", "denied"}:
                plan.last_error = error_message or summary

            plan.updated_at = now.isoformat()
            self._write_plan(plan)
            return plan

    def add_notification(self, notification: AutomationNotification) -> AutomationNotification:
        with self._locked():
            items = self._load_notifications()
            items.insert(0, notification.to_dict())
            self._save_notifications(items[:500])
            return notification

    def list_notifications(self, *, user_id: str, unread_only: bool = False, limit: int = 50) -> list[AutomationNotification]:
        with self._locked():
            raw = self._load_notifications()
            out: list[AutomationNotification] = []
            for item in raw:
                if item.get("user_id") != user_id:
                    continue
                if unread_only and item.get("read"):
                    continue
                out.append(AutomationNotification.from_dict(item))
                if len(out) >= limit:
                    break
            return out

    def get_notification(self, notification_id: str, *, user_id: str) -> AutomationNotification:
        with self._locked():
            for item in self._load_notifications():
                if item.get("notification_id") == notification_id and item.get("user_id") == user_id:
                    return AutomationNotification.from_dict(item)
            raise AutomationNotFoundError("通知不存在或无权访问。")

    def mark_notification_read(self, notification_id: str, *, user_id: str) -> AutomationNotification:
        with self._locked():
            raw = self._load_notifications()
            for item in raw:
                if item.get("notification_id") == notification_id and item.get("user_id") == user_id:
                    item["read"] = True
                    self._save_notifications(raw)
                    return AutomationNotification.from_dict(item)
            raise AutomationNotFoundError("通知不存在或无权访问。")

    def record_scheduler_heartbeat(
        self,
        *,
        worker_id: str,
        scanned_count: int = 0,
        last_error: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """记录真实调度进程最近一次心跳与扫描结果（R11）。"""
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        payload = {
            "worker_id": worker_id,
            "last_heartbeat_utc": now.isoformat(),
            "last_success_scan_utc": now.isoformat() if not last_error else None,
            "scanned_count": int(scanned_count),
            "last_error": last_error,
        }
        with self._locked():
            tmp = self.heartbeat_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.heartbeat_path)
        return payload

    def get_scheduler_heartbeat(
        self,
        *,
        now_utc: datetime | None = None,
        max_stale_seconds: int = 120,
    ) -> dict[str, Any]:
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if not self.heartbeat_path.is_file():
            return {"status": "unknown", "healthy": False, "last_heartbeat_utc": None}
        try:
            raw = json.loads(self.heartbeat_path.read_text(encoding="utf-8"))
            ts_str = raw.get("last_heartbeat_utc")
            if not ts_str:
                return {"status": "unknown", "healthy": False, "last_heartbeat_utc": None}
            age = (now - datetime.fromisoformat(ts_str).astimezone(timezone.utc)).total_seconds()
            healthy = age <= max_stale_seconds and not raw.get("last_error")
            return {
                "status": "active" if healthy else "stale",
                "healthy": healthy,
                "age_seconds": round(max(0.0, age), 2),
                "worker_id": raw.get("worker_id"),
                "last_heartbeat_utc": ts_str,
                "last_success_scan_utc": raw.get("last_success_scan_utc"),
                "last_error": raw.get("last_error"),
            }
        except Exception:
            return {"status": "unknown", "healthy": False, "last_heartbeat_utc": None}

    def get_health_snapshot(
        self,
        *,
        user_id: str | None = None,
        is_admin: bool = False,
        executor_ready: bool | None = None,
        scheduler_active: bool = False,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """部署与排障快照：普通成员严格按身份过滤，管理员全量统计且对错误摘要脱敏（R02/R11）。"""
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if is_admin:
            plans = self.list_plans()
            scope = "all_users_admin"
        else:
            if not user_id:
                plans = []
            else:
                plans = self.list_plans(user_id=user_id)
            scope = "current_user_only"

        enabled = [p for p in plans if p.status == PLAN_STATUS_ENABLED]
        paused = [p for p in plans if p.status == PLAN_STATUS_PAUSED]
        backlog = 0
        verified_completed = 0
        unverified_legacy_completed = 0
        recent_failures: list[dict[str, Any]] = []
        for p in enabled:
            if p.next_run_at_utc:
                try:
                    if datetime.fromisoformat(p.next_run_at_utc).astimezone(timezone.utc) <= now:
                        backlog += 1
                except ValueError:
                    pass
        for p in plans:
            for d in p.deliveries:
                if d.status == "completed":
                    if d.result_verification == "unverified_legacy":
                        unverified_legacy_completed += 1
                    else:
                        verified_completed += 1
            for d in reversed(p.deliveries[-5:]):
                if d.status in {"failed", "denied"}:
                    err_msg = _redact_error_summary(d.error_message) if is_admin else d.error_message
                    recent_failures.append(
                        {
                            "plan_id": p.plan_id,
                            "plan_name": p.name if not is_admin else f"plan:{p.plan_id[-6:]}",
                            "delivery_id": d.delivery_id,
                            "status": d.status,
                            "error_message": err_msg,
                            "created_at": d.created_at,
                        }
                    )
        hb = self.get_scheduler_heartbeat(now_utc=now)
        if is_admin:
            hb["last_error"] = _redact_error_summary(hb.get("last_error"))
        else:
            hb = {k: v for k, v in hb.items() if k not in {"last_error", "worker_id"}}
        effective_scheduler_active = bool(scheduler_active or hb.get("healthy"))
        return {
            "scope": scope,
            "scheduler_backend": "harness_local_flock_scheduler",
            "agno_scheduler_status": "deferred_f6_missing_mysql_and_croniter",
            "executor_ready": executor_ready if executor_ready is not None else False,
            "manual_execution_enabled": bool(executor_ready),
            "event_execution_enabled": bool(executor_ready),
            "scheduled_execution_enabled": effective_scheduler_active,
            "scheduler_heartbeat": hb,
            "total_plans": len(plans),
            "enabled_plans": len(enabled),
            "paused_plans": len(paused),
            "due_backlog": backlog,
            "verified_completed_deliveries": verified_completed,
            "unverified_legacy_deliveries": unverified_legacy_completed,
            "recent_failures": recent_failures[:10],
            "worker_heartbeat": hb["status"] if hb["status"] != "unknown" else ("active" if scheduler_active else "unknown"),
            "checked_at_utc": now.isoformat(),
        }

    def _plan_path(self, plan_id: str) -> Path:
        return self.plans_dir / f"{plan_id}.json"

    def _write_plan(self, plan: AutomationPlan) -> None:
        path = self._plan_path(plan.plan_id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _read_plan(self, plan_id: str) -> AutomationPlan | None:
        return self._read_plan_path(self._plan_path(plan_id))

    def _read_plan_path(self, path: Path) -> AutomationPlan | None:
        if not path.is_file():
            return None
        try:
            return AutomationPlan.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            return None

    def _load_dedupe(self) -> dict[str, str]:
        if not self.dedupe_path.is_file():
            return {}
        try:
            data = json.loads(self.dedupe_path.read_text(encoding="utf-8"))
            return dict(data) if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_dedupe(self, data: dict[str, str]) -> None:
        tmp = self.dedupe_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.dedupe_path)

    def _load_notifications(self) -> list[dict[str, Any]]:
        if not self.notifications_path.is_file():
            return []
        try:
            data = json.loads(self.notifications_path.read_text(encoding="utf-8"))
            return list(data) if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _save_notifications(self, data: list[dict[str, Any]]) -> None:
        tmp = self.notifications_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.notifications_path)


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}")
_SECRET_RE = re.compile(r"(?:sk-|Bearer\s+|token[=:]\s*)[A-Za-z0-9_\-]{6,}", re.IGNORECASE)


def _redact_error_summary(text: str | None) -> str | None:
    if not text:
        return text
    cleaned = _EMAIL_RE.sub("[redacted-email]", str(text))
    cleaned = _PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _SECRET_RE.sub("[redacted-secret]", cleaned)
    return cleaned[:160]
