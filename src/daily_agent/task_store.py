"""阶段 2.1 持久化任务存储（原子落盘、文件锁单领取、请求去重、回执与单次确认）。

不改动 MySQL 表结构（零 DDL），通过 AppPaths.data_dir / "tasks" + fcntl 文件锁
保证同一主机跨进程重启可恢复、并发领取只有一个赢家、过期执行者写回被拒绝。
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
import socket
import json
from pathlib import Path
import threading
from typing import Any, Iterator
import uuid

from daily_agent.paths import AppPaths
from daily_agent.task_models import (
    ConfirmationTicket,
    OperationReceipt,
    STEP_STATUS_COMPLETED,
    STEP_STATUS_FAILED,
    STEP_STATUS_INVALIDATED,
    STEP_STATUS_NEEDS_VERIFICATION,
    STEP_STATUS_PENDING,
    TASK_STATUS_CANCELLED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_NEEDS_VERIFICATION,
    TASK_STATUS_PAUSED,
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_WAITING_CONFIRMATION,
    TASK_STATUS_WAITING_INPUT,
    TASK_TERMINAL_STATUSES,
    TaskAttempt,
    TaskBudget,
    TaskInstruction,
    TaskRecord,
    TaskStep,
    utc_now_iso,
)

_VOLATILE_FINGERPRINT_KEYS = frozenset(
    {"timestamp", "created_at", "updated_at", "request_time", "sent_at", "client_timestamp", "nonce"}
)

_UNCLAIMABLE_STATUSES = frozenset(
    {
        TASK_STATUS_WAITING_CONFIRMATION,
        TASK_STATUS_WAITING_INPUT,
        TASK_STATUS_NEEDS_VERIFICATION,
    }
) | TASK_TERMINAL_STATUSES


class TaskStoreError(ValueError):
    """任务存储基础异常。"""


class TaskNotFoundError(TaskStoreError):
    """任务不存在或不属于当前用户。"""


class TaskConflictError(TaskStoreError):
    """幂等请求编号冲突（内容不同）或状态不允许操作。"""


class StaleWorkerError(TaskStoreError):
    """旧执行进程/失效租约尝试覆盖终态或新尝试结果时抛出。"""


def _canonicalize_value(value: Any) -> Any:
    """规范化任意嵌套结构用于稳定指纹计算：统一键序、忽略无关时间戳，保留列表业务顺序。"""
    if isinstance(value, dict):
        return {
            str(k): _canonicalize_value(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
            if str(k) not in _VOLATILE_FINGERPRINT_KEYS
        }
    if isinstance(value, (set, frozenset)):
        return sorted((_canonicalize_value(v) for v in value), key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
    if isinstance(value, (list, tuple)):
        return [_canonicalize_value(v) for v in value]
    if isinstance(value, str):
        return " ".join(value.split())
    return value


def compute_request_fingerprint(
    query: str,
    *,
    session_id: str,
    project_id: str | None = None,
    active_requirements: list[str] | None = None,
    steps: list[TaskStep] | None = None,
    budget: TaskBudget | None = None,
    parent_task_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """用服务端解析后的完整业务请求生成稳定去重指纹（R06）。"""
    normalized_query = " ".join(str(query or "").split())
    normalized_reqs = [" ".join(str(r or "").split()) for r in (active_requirements if active_requirements is not None else [normalized_query])]
    normalized_steps = [
        {
            "step_id": str(s.step_id),
            "title": " ".join(str(s.title or "").split()),
            "depends_on": sorted(str(d) for d in (s.depends_on or [])),
            "acceptance_criteria": [" ".join(str(c or "").split()) for c in (s.acceptance_criteria or [])],
        }
        for s in (steps or [])
    ]
    eff_budget = budget or TaskBudget()
    normalized_budget = {
        "max_tool_calls": int(eff_budget.max_tool_calls),
        "max_duration_seconds": int(eff_budget.max_duration_seconds),
        "max_replans": int(eff_budget.max_replans),
    }
    payload = json.dumps(
        {
            "version": 2,
            "query": normalized_query,
            "session_id": str(session_id or ""),
            "project_id": project_id or None,
            "active_requirements": normalized_reqs,
            "steps": normalized_steps,
            "budget": normalized_budget,
            "parent_task_id": parent_task_id or None,
            "extra": _canonicalize_value(extra or {}),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def validate_plan_dag(steps: list[TaskStep]) -> None:
    """服务端校验计划步骤：检查缺失依赖、重名步骤与循环依赖（2.2.2）。"""
    ids = [s.step_id for s in steps]
    if len(ids) != len(set(ids)):
        raise TaskStoreError("计划步骤存在重复的 step_id。")
    id_set = set(ids)
    for step in steps:
        for dep in step.depends_on:
            if dep not in id_set:
                raise TaskStoreError(f"步骤 {step.step_id} 依赖不存在的步骤 {dep}。")
    # Kahn 算法检测环
    indegree = {s.step_id: len(s.depends_on) for s in steps}
    dependents: dict[str, list[str]] = {s.step_id: [] for s in steps}
    for s in steps:
        for dep in s.depends_on:
            dependents[dep].append(s.step_id)
    queue = [sid for sid, deg in indegree.items() if deg == 0]
    visited = 0
    while queue:
        curr = queue.pop(0)
        visited += 1
        for nxt in dependents[curr]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited != len(steps):
        raise TaskStoreError("计划步骤存在循环依赖，已拒绝执行。")


class TaskStore:
    """支持跨进程重启、请求去重、单执行者租约与操作回执的持久化任务存储。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or (AppPaths.discover().data_dir / "tasks")).resolve()
        self.records_dir = self.root / "records"
        self.index_path = self.root / "request_index.json"
        self.lock_path = self.root / ".tasks.lock"
        self._thread_lock = threading.RLock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        self.records_dir.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            with open(self.lock_path, "a+", encoding="utf-8") as lock_fp:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)

    def create_or_dedupe_task(
        self,
        *,
        user_id: str,
        session_id: str,
        original_goal: str,
        active_requirements: list[str] | None = None,
        steps: list[TaskStep] | None = None,
        budget: TaskBudget | None = None,
        client_request_id: str | None = None,
        project_id: str | None = None,
        parent_task_id: str | None = None,
        extra_fingerprint: dict[str, Any] | None = None,
        attachment_ids: list[str] | None = None,
    ) -> tuple[TaskRecord, bool]:
        """创建任务或按 (user_id, client_request_id) 幂等去重。

        返回 (task, created)；同请求编号但正文不同抛 TaskConflictError（B1）。
        """
        step_list = list(steps or [])
        if step_list:
            validate_plan_dag(step_list)
        resolved_budget = budget or TaskBudget()
        resolved_reqs = list(active_requirements) if active_requirements is not None else [original_goal]
        fingerprint = compute_request_fingerprint(
            original_goal,
            session_id=session_id,
            project_id=project_id,
            active_requirements=resolved_reqs,
            steps=step_list,
            budget=resolved_budget,
            parent_task_id=parent_task_id,
            extra=extra_fingerprint,
        )

        with self._locked():
            req_index = self._load_index()
            if client_request_id:
                idx_key = f"{user_id}::{client_request_id}"
                existing_task_id = req_index.get(idx_key)
                if existing_task_id:
                    existing = self._read_record(existing_task_id)
                    if existing and existing.user_id == user_id:
                        if not existing.request_fingerprint or existing.request_fingerprint != fingerprint:
                            raise TaskConflictError("相同请求编号对应的任务内容、项目或参数不一致（或旧指纹无法核验等价性），已拒绝复用。")
                        return existing, False

            task_id = f"task-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            record = TaskRecord(
                task_id=task_id,
                user_id=user_id,
                session_id=session_id,
                project_id=project_id,
                original_goal=original_goal,
                active_requirements=resolved_reqs,
                status=TASK_STATUS_QUEUED,
                budget=resolved_budget,
                client_request_id=client_request_id,
                request_fingerprint=fingerprint,
                parent_task_id=parent_task_id,
                steps=step_list,
                attachment_ids=list(attachment_ids or []),
                created_at=now,
                updated_at=now,
            )
            self._write_record(record)
            if client_request_id:
                req_index[f"{user_id}::{client_request_id}"] = task_id
                self._save_index(req_index)
            return record, True

    def get_task(self, task_id: str, *, user_id: str) -> TaskRecord:
        with self._locked():
            record = self._read_record(task_id)
            if record is None or record.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            return record

    def list_tasks(
        self,
        *,
        user_id: str,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[TaskRecord]:
        with self._locked():
            items: list[TaskRecord] = []
            for path in self.records_dir.glob("*.json"):
                rec = self._read_path(path)
                if rec is None or rec.user_id != user_id:
                    continue
                if session_id is not None and rec.session_id != session_id:
                    continue
                if status is not None and rec.status != status:
                    continue
                items.append(rec)
            items.sort(key=lambda r: r.updated_at, reverse=True)
            return items[: max(1, min(100, int(limit)))]

    def list_all_tasks(self, *, user_id: str | None = None) -> list[TaskRecord]:
        """按身份列出全部任务（不做静默 100 条截断，用于准确看板统计 R03）。"""
        with self._locked():
            items: list[TaskRecord] = []
            for path in self.records_dir.glob("*.json"):
                rec = self._read_path(path)
                if rec is None:
                    continue
                if user_id is not None and rec.user_id != user_id:
                    continue
                items.append(rec)
            items.sort(key=lambda r: r.updated_at, reverse=True)
            return items

    def bind_inputs(self, task_id: str, *, user_id: str, attachment_ids: list[str]) -> None:
        with self._locked():
            rec = self._read_record(task_id)
            if not rec or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在。")
            if rec.status not in {TASK_STATUS_QUEUED, TASK_STATUS_PAUSED}:
                raise TaskConflictError("仅待执行或暂停的任务可更换附件。")
            if rec.attachment_ids != attachment_ids and any(t.status == "confirmed" for t in rec.confirmations):
                raise TaskConflictError("确认后不可更换输入，请重新发起。")
            if rec.attachment_ids != attachment_ids:
                rec.attachment_ids = list(attachment_ids)
                rec.version += 1
                rec.updated_at = utc_now_iso()
                self._write_record(rec)

    def charge_repair(self, task_id: str, *, user_id: str, lease_token: int) -> None:
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            if rec.budget.used_replans >= rec.budget.max_replans:
                raise TaskConflictError("已耗尽修复预算。")
            rec.budget.used_replans += 1
            self._write_record(rec)

    @staticmethod
    def _owner_exited(rec: TaskRecord) -> bool:
        # 仅回收可证明已退出的本机进程。跨节点或身份未知的执行者不可抢占。
        if not rec.lease_pid or rec.lease_host != socket.gethostname():
            return False
        try:
            os.kill(rec.lease_pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False

    def public_task(self, rec: TaskRecord) -> dict:
        """只返回工作台需要的摘要，恢复用的源表缓存和本机进程信息留在服务端。"""
        from daily_agent.services.task_actions import compute_allowed_actions

        result = rec.to_dict()
        can_resume = rec.status == "running" and self._owner_exited(rec)
        result["can_resume"] = can_resume
        result["allowed_actions"] = compute_allowed_actions(rec, can_resume=can_resume)
        result["member_runs"] = [m.to_summary_dict() for m in rec.member_runs]
        result["verified_step_count"] = sum(1 for s in rec.steps if s.status == STEP_STATUS_COMPLETED)
        result["required_step_count"] = len(rec.steps)
        for key in ("lease_host", "lease_pid"):
            result.pop(key, None)
        for step in result["steps"]:
            step.pop("output_data", None)
        return result

    def claim_task(
        self,
        task_id: str,
        *,
        user_id: str,
        worker_id: str,
        force_takeover: bool = False,
    ) -> tuple[TaskRecord, int] | None:
        """原子领取任务：仅允许可领取状态且无有效执行权的任务被领取（R07）。

        同名或异名执行者在已有有效租约时均不得重复领取；等待确认、待核实或终态不可领取。
        """
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            if rec.status in _UNCLAIMABLE_STATUSES or rec.cancel_requested:
                return None
            if rec.status not in {TASK_STATUS_QUEUED, TASK_STATUS_PAUSED, TASK_STATUS_RUNNING}:
                return None
            if rec.lease_owner is not None:
                if not force_takeover and not self._owner_exited(rec):
                    return None
                if any(r.status in {"prepared", "unverified"} and not r.operation_id.startswith("write-excel-")
                       for r in rec.receipts):
                    rec.status = TASK_STATUS_NEEDS_VERIFICATION
                    rec.blocker = "前次操作缺少可靠回执，需先核实。"
                    rec.version += 1
                    rec.updated_at = utc_now_iso()
                    if rec.attempts and not rec.attempts[-1].finished_at:
                        rec.attempts[-1].status = rec.status
                        rec.attempts[-1].finished_at = rec.updated_at
                    rec.lease_owner = None
                    rec.lease_token += 1
                    self._write_record(rec)
                    return None
                if rec.attempts and not rec.attempts[-1].finished_at:
                    rec.attempts[-1].status = "interrupted"
                    rec.attempts[-1].finished_at = utc_now_iso()
            rec.pause_requested = False
            rec.lease_pid = os.getpid()
            rec.lease_host = socket.gethostname()
            rec.lease_owner = worker_id
            rec.lease_token += 1
            rec.status = TASK_STATUS_RUNNING
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec, rec.lease_token

    def verify_active_lease(self, task_id: str, *, user_id: str, lease_token: int) -> bool:
        """实际调用前复查执行权是否仍有效且未被取消/接管（R07）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                return False
            if rec.status in TASK_TERMINAL_STATUSES or rec.cancel_requested:
                return False
            if rec.lease_owner is None or rec.lease_token != lease_token:
                return False
            return True

    def release_lease(
        self,
        task_id: str,
        *,
        user_id: str,
        lease_token: int,
        pause_task: bool = False,
    ) -> None:
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                return
            if rec.lease_token == lease_token and rec.lease_owner is not None:
                rec.lease_owner = None
                rec.lease_token += 1
                if rec.status == TASK_STATUS_RUNNING and not rec.cancel_requested:
                    rec.status = TASK_STATUS_PAUSED if pause_task else TASK_STATUS_QUEUED
                rec.pause_requested = False
                rec.updated_at = utc_now_iso()
                rec.version += 1
                if rec.attempts and not rec.attempts[-1].finished_at:
                    rec.attempts[-1].status = TASK_STATUS_PAUSED if pause_task else "interrupted"
                    rec.attempts[-1].finished_at = rec.updated_at
                self._write_record(rec)

    def start_attempt(
        self,
        task_id: str,
        *,
        user_id: str,
        run_id: str,
        worker_id: str,
        lease_token: int,
        step_id: str | None = None,
        framework_run_id: str | None = None,
    ) -> TaskAttempt:
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            prev_run = rec.attempts[-1].run_id if rec.attempts else None
            attempt = TaskAttempt(
                attempt_id=f"att-{uuid.uuid4().hex[:12]}",
                run_id=run_id,
                framework_run_id=framework_run_id,
                step_id=step_id,
                previous_run_id=prev_run,
                attempt_number=len(rec.attempts) + 1,
                worker_id=worker_id,
                status=TASK_STATUS_RUNNING,
            )
            rec.attempts.append(attempt)
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return attempt

    def update_step(
        self,
        task_id: str,
        *,
        user_id: str,
        step_id: str,
        lease_token: int,
        status: str,
        output_summary: str | None = None,
        output_data: dict[str, Any] | None = None,
        input_versions: dict[str, str] | None = None,
        evidence_refs: list[str] | None = None,
        artifact_ids: list[str] | None = None,
        error_message: str | None = None,
        tool_calls_delta: int = 0,
    ) -> TaskRecord:
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            step = next((s for s in rec.steps if s.step_id == step_id), None)
            if step is None:
                raise TaskStoreError(f"步骤 {step_id} 不存在。")
            step.status = status
            if output_summary is not None:
                step.output_summary = output_summary
            if output_data is not None:
                step.output_data = dict(output_data)
            if input_versions is not None:
                step.input_versions = dict(input_versions)
            if evidence_refs:
                for ref in evidence_refs:
                    if ref not in step.evidence_refs:
                        step.evidence_refs.append(ref)
            if artifact_ids:
                for aid in artifact_ids:
                    if aid not in step.artifact_ids:
                        step.artifact_ids.append(aid)
            step.error_message = error_message
            if tool_calls_delta > 0:
                step.used_tool_calls += int(tool_calls_delta)
                rec.budget.used_tool_calls += int(tool_calls_delta)
            step.updated_at = utc_now_iso()
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec

    def register_receipt(
        self,
        task_id: str,
        *,
        user_id: str,
        lease_token: int,
        step_id: str,
        operation_id: str,
        operation_type: str,
        target: str,
        args_summary: dict[str, Any] | None = None,
        auth_scope: str = "user",
        before_state: str | None = None,
        status: str = "prepared",
    ) -> OperationReceipt:
        """写操作执行前登记操作回执；同 operation_id 幂等返回原回执。"""
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            existing = next((r for r in rec.receipts if r.operation_id == operation_id), None)
            if existing is not None:
                return existing
            receipt = OperationReceipt(
                receipt_id=f"rcpt-{uuid.uuid4().hex[:12]}",
                operation_id=operation_id,
                task_id=task_id,
                step_id=step_id,
                operation_type=operation_type,
                target=target,
                args_summary=dict(args_summary or {}),
                auth_scope=auth_scope,
                before_state=before_state,
                status=status,
            )
            rec.receipts.append(receipt)
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return receipt

    def update_receipt(
        self,
        task_id: str,
        *,
        user_id: str,
        lease_token: int,
        operation_id: str,
        status: str,
        after_state: str | None = None,
        result_id: str | None = None,
        artifact_sha256: str | None = None,
    ) -> OperationReceipt:
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            receipt = next((r for r in rec.receipts if r.operation_id == operation_id), None)
            if receipt is None:
                raise TaskStoreError(f"回执 {operation_id} 不存在。")
            receipt.status = status
            if after_state is not None:
                receipt.after_state = after_state
            if result_id is not None:
                receipt.result_id = result_id
            if artifact_sha256 is not None:
                receipt.artifact_sha256 = artifact_sha256
            receipt.updated_at = utc_now_iso()
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return receipt

    def record_framework_run(self, task_id, *, user_id, lease_token, framework_run_id):
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            rec.attempts[-1].framework_run_id = framework_run_id
            self._write_record(rec)

    def finish_task(
        self,
        task_id: str,
        *,
        user_id: str,
        lease_token: int,
        status: str,
        blocker: str | None = None,
        next_action: str | None = None,
        expected_plan_version: int | None = None,
    ) -> TaskRecord:
        """终态或暂停态写回；禁止失效租约或取消后覆盖已确认终态（B6）。"""
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            if rec.pause_requested and status == TASK_STATUS_COMPLETED:
                status = TASK_STATUS_PAUSED
                blocker = "用户请求暂停"
            if expected_plan_version is not None and rec.plan_version != expected_plan_version:
                status = TASK_STATUS_PAUSED
                blocker = "计划已变更，请按最新口径继续"
            rec.status = status
            rec.blocker = blocker
            rec.next_action = next_action
            if rec.attempts and not rec.attempts[-1].finished_at:
                rec.attempts[-1].status = status
                rec.attempts[-1].finished_at = utc_now_iso()
            if status in TASK_TERMINAL_STATUSES or status in {
                TASK_STATUS_PAUSED,
                TASK_STATUS_WAITING_CONFIRMATION,
                TASK_STATUS_NEEDS_VERIFICATION,
            }:
                rec.lease_owner = None
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec

    def invalidate_steps(
        self,
        task_id: str,
        *,
        user_id: str,
        lease_token: int,
        step_ids: list[str],
        reason: str,
    ) -> TaskRecord:
        """在活跃租约下显式使步骤及其下游失效并记录失效原因（R04）。"""
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            affected = _collect_with_downstream(rec.steps, set(step_ids))
            now = utc_now_iso()
            for step in rec.steps:
                if step.step_id in affected and step.status != STEP_STATUS_PENDING:
                    step.status = STEP_STATUS_INVALIDATED
                    step.updated_at = now
            if reason and reason not in rec.plan_change_notes:
                rec.plan_change_notes.append(reason)
            rec.version += 1
            rec.updated_at = now
            self._write_record(rec)
            return rec

    def request_pause(self, task_id: str, *, user_id: str) -> TaskRecord:
        with self._locked():
            rec = self._read_record(task_id)
            if not rec or rec.user_id != user_id:
                raise TaskNotFoundError("未找到任务")
            if rec.status != TASK_STATUS_RUNNING or rec.cancel_requested:
                raise TaskConflictError("只能暂停运行中的任务")
            rec.pause_requested = True
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec

    def cancel_task(self, task_id: str, *, user_id: str, reason: str = "用户取消任务") -> TaskRecord:
        """请求并落地取消；同步作废所有待确认票据与旧执行权，若已终态则不被覆盖（R05/B6）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            if rec.status in TASK_TERMINAL_STATUSES:
                return rec
            now = utc_now_iso()
            rec.cancel_requested = True
            rec.status = TASK_STATUS_CANCELLED
            rec.blocker = reason
            rec.next_action = None
            rec.lease_owner = None
            rec.lease_token += 1  # 立即作废在途旧执行者租约，防止后续写回覆盖取消终态
            for ticket in rec.confirmations:
                if ticket.status == "pending":
                    ticket.status = "invalidated"
                    ticket.consumed_at = now
            if rec.attempts and rec.attempts[-1].finished_at is None:
                rec.attempts[-1].status = TASK_STATUS_CANCELLED
                rec.attempts[-1].finished_at = now
            rec.version += 1
            rec.updated_at = now
            self._write_record(rec)
            return rec

    def submit_instruction(
        self,
        task_id: str,
        *,
        user_id: str,
        client_request_id: str,
        kind: str,
        content: str,
        invalidated_step_ids: list[str] | None = None,
    ) -> tuple[TaskRecord, TaskInstruction]:
        """提交执行中补充要求（amend）或排队独立问题（queue），保证不混入当前计划（B4/R05/R06）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            normalized_content = content.strip()
            existing = next((i for i in rec.instructions if i.client_request_id == client_request_id), None)
            if existing is not None:
                if existing.kind != kind or existing.content != normalized_content:
                    raise TaskConflictError("相同指令请求编号对应的内容或类型不一致，已拒绝复用。")
                return rec, existing

            if rec.status in TASK_TERMINAL_STATUSES or rec.cancel_requested:
                raise TaskConflictError(f"任务已处于终态 {rec.status}，请新开任务。")
            if kind == "amend":
                if rec.budget.used_replans >= rec.budget.max_replans:
                    raise TaskConflictError(f"计划调整已达上限（{rec.budget.max_replans} 次），请新开任务或手动确认。")
                rec.plan_version += 1
                rec.budget.used_replans += 1
                if normalized_content and normalized_content not in rec.active_requirements:
                    rec.active_requirements.append(normalized_content)
                affected: list[str] = []
                if invalidated_step_ids:
                    affected = _collect_with_downstream(rec.steps, set(invalidated_step_ids))
                    for step in rec.steps:
                        if step.step_id in affected and step.status == STEP_STATUS_COMPLETED:
                            step.status = STEP_STATUS_INVALIDATED
                            step.updated_at = utc_now_iso()
                # 计划或输入修订后，使尚未消费的旧确认票据全部失效（R05）
                now_amend = utc_now_iso()
                for ticket in rec.confirmations:
                    if ticket.status == "pending":
                        ticket.status = "invalidated"
                        ticket.consumed_at = now_amend
                rec.plan_change_notes.append(
                    f"v{rec.plan_version} 追加要求：{normalized_content}（受影响步骤：{','.join(affected) or '下一步生效'}）"
                )

            inst = TaskInstruction(
                instruction_id=f"inst-{uuid.uuid4().hex[:12]}",
                client_request_id=client_request_id,
                kind=kind,
                content=normalized_content,
                plan_version=rec.plan_version,
                applied_at_step=(invalidated_step_ids[0] if invalidated_step_ids else None),
                status="applied" if kind == "amend" else "pending",
            )
            rec.instructions.append(inst)
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec, inst

    def advance_followup(self, task_id, user_id, instruction_id, before, after, answer=None):
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id or rec.status != TASK_STATUS_COMPLETED:
                return False
            inst = next((i for i in rec.instructions if i.instruction_id == instruction_id), None)
            if not inst or inst.kind != "queue" or inst.status != before:
                return False
            inst.status = after
            inst.answer = answer
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return True

    def cancel_queued_instruction(self, task_id: str, *, user_id: str, instruction_id: str) -> TaskRecord:
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            inst = next((i for i in rec.instructions if i.instruction_id == instruction_id), None)
            if inst is None:
                raise TaskStoreError("排队指令不存在。")
            if inst.kind != "queue" or inst.status != "pending":
                raise TaskConflictError("仅可取消尚未开始的排队问题。")
            inst.status = "cancelled"
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec

    def prepare_step_retry(self, task_id: str, *, user_id: str, step_id: str) -> TaskRecord:
        """保留前置有效步骤，仅接受可重试的失败步骤，严禁复活取消/完成/运行中/待核实任务（R05）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            if rec.cancel_requested or rec.status == TASK_STATUS_CANCELLED:
                raise TaskConflictError("已取消的任务为不可逆终态，禁止通过步骤重试重新排队；请新建任务并关联原编号。")
            if rec.status in {TASK_STATUS_COMPLETED, TASK_STATUS_RUNNING, TASK_STATUS_NEEDS_VERIFICATION, TASK_STATUS_WAITING_CONFIRMATION}:
                raise TaskConflictError(f"任务当前状态为 {rec.status}，不允许直接重试步骤。")
            target_step = next((s for s in rec.steps if s.step_id == step_id), None)
            if target_step is None:
                raise TaskStoreError(f"步骤 {step_id} 不存在。")
            if target_step.status != STEP_STATUS_FAILED:
                raise TaskConflictError(
                    f"步骤 {step_id} 当前状态为 {target_step.status}，仅允许重试失败（failed）步骤。"
                )
            affected = _collect_with_downstream(rec.steps, {step_id})
            for step in rec.steps:
                if step.step_id in affected:
                    if step.status == STEP_STATUS_NEEDS_VERIFICATION:
                        raise TaskConflictError(f"下游步骤 {step.step_id} 结果待核实，禁止直接重试。")
                    step.status = STEP_STATUS_PENDING
                    step.error_message = None
                    step.updated_at = utc_now_iso()
            rec.status = TASK_STATUS_QUEUED
            rec.blocker = None
            rec.lease_owner = None
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec

    def issue_confirmation(
        self,
        task_id: str,
        *,
        user_id: str,
        lease_token: int,
        step_id: str,
        target: str,
        args_summary: dict[str, Any],
        auth_scope: str,
        summary: str,
    ) -> ConfirmationTicket:
        args_hash = hashlib.sha256(
            json.dumps(args_summary, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:24]
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            ticket = ConfirmationTicket(
                confirmation_id=f"cfm-{uuid.uuid4().hex[:12]}",
                step_id=step_id,
                target=target,
                args_hash=args_hash,
                auth_scope=auth_scope,
                summary=summary,
                plan_version=rec.plan_version,
            )
            rec.confirmations.append(ticket)
            rec.lease_token += 1
            rec.status = TASK_STATUS_WAITING_CONFIRMATION
            if rec.attempts and not rec.attempts[-1].finished_at:
                rec.attempts[-1].status = rec.status
                rec.attempts[-1].finished_at = utc_now_iso()
            rec.blocker = f"等待确认：{summary}"
            rec.next_action = "确认后继续执行，取消则中止该操作"
            rec.lease_owner = None
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return ticket

    def consume_confirmation(
        self,
        task_id: str,
        *,
        user_id: str,
        confirmation_id: str,
        approved: bool,
        expected_target: str | None = None,
        expected_args_summary: dict[str, Any] | None = None,
        expected_auth_scope: str | None = None,
        permission_ok: bool = True,
    ) -> tuple[ConfirmationTicket, bool]:
        """在同一原子锁内校验服务端状态、计划版本、权限与参数；取消终态绝不可反转（R05/B5）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            ticket = next((c for c in rec.confirmations if c.confirmation_id == confirmation_id), None)
            if ticket is None:
                raise TaskStoreError("确认单不存在。")
            if ticket.status != "pending":
                return ticket, False

            now = utc_now_iso()
            # 1) 优先以服务端实际记录校验状态、取消标记与计划版本（绝不依赖客户端可选字段）
            if (
                rec.cancel_requested
                or rec.status in TASK_TERMINAL_STATUSES
                or rec.status != TASK_STATUS_WAITING_CONFIRMATION
                or ticket.plan_version != rec.plan_version
                or not permission_ok
            ):
                ticket.status = "invalidated"
                ticket.consumed_at = now
                if not rec.cancel_requested and rec.status not in TASK_TERMINAL_STATUSES:
                    rec.blocker = (
                        "权限已撤销，原确认已失效，已阻止执行。"
                        if not permission_ok
                        else "任务状态或计划版本已变更，原确认已失效。"
                    )
                rec.version += 1
                rec.updated_at = now
                self._write_record(rec)
                return ticket, False

            # 2) 对象、参数或权限范围发生变化时使原确认失效
            if expected_target is not None and ticket.target != expected_target:
                ticket.status = "invalidated"
            elif expected_auth_scope is not None and ticket.auth_scope != expected_auth_scope:
                ticket.status = "invalidated"
            elif expected_args_summary is not None:
                expected_hash = hashlib.sha256(
                    json.dumps(expected_args_summary, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()[:24]
                if ticket.args_hash != expected_hash:
                    ticket.status = "invalidated"

            if ticket.status == "invalidated":
                ticket.consumed_at = now
                rec.blocker = "操作目标、参数或权限已变化，原确认已失效，需重新确认。"
                rec.version += 1
                rec.updated_at = now
                self._write_record(rec)
                return ticket, False

            ticket.status = "confirmed" if approved else "rejected"
            ticket.consumed_at = now
            rec.status = TASK_STATUS_QUEUED if approved else TASK_STATUS_CANCELLED
            if not approved:
                rec.cancel_requested = True
                rec.lease_token += 1
            rec.blocker = None if approved else "用户拒绝了待确认操作"
            rec.version += 1
            rec.updated_at = now
            self._write_record(rec)
            return ticket, True

    def _require_active_lease(self, task_id: str, *, user_id: str, lease_token: int) -> TaskRecord:
        rec = self._read_record(task_id)
        if rec is None or rec.user_id != user_id:
            raise TaskNotFoundError("任务不存在或不属于当前用户。")
        if rec.status in TASK_TERMINAL_STATUSES:
            raise StaleWorkerError(f"任务已处于终态 {rec.status}，拒绝覆盖写回。")
        if rec.cancel_requested:
            raise StaleWorkerError("任务已请求取消，拒绝旧执行者继续写回。")
        if rec.lease_owner is None or rec.status != TASK_STATUS_RUNNING or rec.lease_token != lease_token:
            raise StaleWorkerError(f"执行租约已失效（请求={lease_token}，当前={rec.lease_token}），写回被拒绝。")
        return rec

    def _record_path(self, task_id: str) -> Path:
        return self.records_dir / f"{task_id}.json"

    def _write_record(self, record: TaskRecord) -> None:
        path = self._record_path(record.task_id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _read_record(self, task_id: str) -> TaskRecord | None:
        return self._read_path(self._record_path(task_id))

    def _read_path(self, path: Path) -> TaskRecord | None:
        if not path.is_file():
            return None
        try:
            return TaskRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            return None

    def _load_index(self) -> dict[str, str]:
        if not self.index_path.is_file():
            return {}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            return dict(raw) if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_index(self, data: dict[str, str]) -> None:
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)


def _collect_with_downstream(steps: list[TaskStep], seeds: set[str]) -> list[str]:
    affected = set(seeds)
    changed = True
    while changed:
        changed = False
        for step in steps:
            if step.step_id not in affected and any(dep in affected for dep in step.depends_on):
                affected.add(step.step_id)
                changed = True
    return [s.step_id for s in steps if s.step_id in affected]
