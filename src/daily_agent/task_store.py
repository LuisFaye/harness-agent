"""阶段 2.1 持久化任务存储（原子落盘、文件锁单领取、请求去重、回执与单次确认）。

不改动 MySQL 表结构（零 DDL），通过 AppPaths.data_dir / "tasks" + fcntl 文件锁
保证同一主机跨进程重启可恢复、并发领取只有一个赢家、过期执行者写回被拒绝。
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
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
    STEP_STATUS_INVALIDATED,
    STEP_STATUS_PENDING,
    TASK_STATUS_CANCELLED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_NEEDS_VERIFICATION,
    TASK_STATUS_PAUSED,
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_WAITING_CONFIRMATION,
    TASK_TERMINAL_STATUSES,
    TaskAttempt,
    TaskBudget,
    TaskInstruction,
    TaskRecord,
    TaskStep,
    utc_now_iso,
)


class TaskStoreError(ValueError):
    """任务存储基础异常。"""


class TaskNotFoundError(TaskStoreError):
    """任务不存在或不属于当前用户。"""


class TaskConflictError(TaskStoreError):
    """幂等请求编号冲突（内容不同）或状态不允许操作。"""


class StaleWorkerError(TaskStoreError):
    """旧执行进程/失效租约尝试覆盖终态或新尝试结果时抛出。"""


def compute_request_fingerprint(query: str, *, session_id: str, extra: dict[str, Any] | None = None) -> str:
    payload = json.dumps(
        {"query": " ".join(str(query or "").split()), "session_id": session_id, "extra": extra or {}},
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
    ) -> tuple[TaskRecord, bool]:
        """创建任务或按 (user_id, client_request_id) 幂等去重。

        返回 (task, created)；同请求编号但正文不同抛 TaskConflictError（B1）。
        """
        step_list = list(steps or [])
        if step_list:
            validate_plan_dag(step_list)
        fingerprint = compute_request_fingerprint(original_goal, session_id=session_id, extra=extra_fingerprint)

        with self._locked():
            req_index = self._load_index()
            if client_request_id:
                idx_key = f"{user_id}::{client_request_id}"
                existing_task_id = req_index.get(idx_key)
                if existing_task_id:
                    existing = self._read_record(existing_task_id)
                    if existing and existing.user_id == user_id:
                        if existing.request_fingerprint != fingerprint:
                            raise TaskConflictError("相同请求编号对应的任务内容不一致，已拒绝复用。")
                        return existing, False

            task_id = f"task-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            record = TaskRecord(
                task_id=task_id,
                user_id=user_id,
                session_id=session_id,
                project_id=project_id,
                original_goal=original_goal,
                active_requirements=list(active_requirements or [original_goal]),
                status=TASK_STATUS_QUEUED,
                budget=budget or TaskBudget(),
                client_request_id=client_request_id,
                request_fingerprint=fingerprint,
                parent_task_id=parent_task_id,
                steps=step_list,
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

    def claim_task(
        self,
        task_id: str,
        *,
        user_id: str,
        worker_id: str,
        force_takeover: bool = False,
    ) -> tuple[TaskRecord, int] | None:
        """原子领取任务，同一时刻只允许一个有效执行者持有租约（B1/B6）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            if rec.status in TASK_TERMINAL_STATUSES or rec.cancel_requested:
                return None
            if rec.lease_owner is not None and rec.lease_owner != worker_id and not force_takeover:
                return None
            rec.lease_owner = worker_id
            rec.lease_token += 1
            rec.status = TASK_STATUS_RUNNING
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec, rec.lease_token

    def release_lease(self, task_id: str, *, user_id: str, lease_token: int) -> None:
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                return
            if rec.lease_token == lease_token:
                rec.lease_owner = None
                rec.updated_at = utc_now_iso()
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

    def finish_task(
        self,
        task_id: str,
        *,
        user_id: str,
        lease_token: int,
        status: str,
        blocker: str | None = None,
        next_action: str | None = None,
    ) -> TaskRecord:
        """终态或暂停态写回；禁止失效租约或取消后覆盖已确认终态（B6）。"""
        with self._locked():
            rec = self._require_active_lease(task_id, user_id=user_id, lease_token=lease_token)
            rec.status = status
            rec.blocker = blocker
            rec.next_action = next_action
            if rec.attempts:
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

    def cancel_task(self, task_id: str, *, user_id: str, reason: str = "用户取消任务") -> TaskRecord:
        """请求并落地取消；若任务已确认完成则保持原终态不被覆盖（B6）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            if rec.status in TASK_TERMINAL_STATUSES:
                return rec
            rec.cancel_requested = True
            rec.status = TASK_STATUS_CANCELLED
            rec.blocker = reason
            rec.next_action = None
            rec.lease_owner = None
            rec.lease_token += 1  # 立即作废在途旧执行者租约，防止后续写回覆盖取消终态
            if rec.attempts and rec.attempts[-1].finished_at is None:
                rec.attempts[-1].status = TASK_STATUS_CANCELLED
                rec.attempts[-1].finished_at = utc_now_iso()
            rec.version += 1
            rec.updated_at = utc_now_iso()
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
        """提交执行中补充要求（amend）或排队独立问题（queue），保证不混入当前计划（B4）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            existing = next((i for i in rec.instructions if i.client_request_id == client_request_id), None)
            if existing is not None:
                return rec, existing

            if kind == "amend":
                if rec.budget.used_replans >= rec.budget.max_replans:
                    raise TaskConflictError(f"计划调整已达上限（{rec.budget.max_replans} 次），请新开任务或手动确认。")
                rec.plan_version += 1
                rec.budget.used_replans += 1
                if content.strip() and content.strip() not in rec.active_requirements:
                    rec.active_requirements.append(content.strip())
                affected: list[str] = []
                if invalidated_step_ids:
                    affected = _collect_with_downstream(rec.steps, set(invalidated_step_ids))
                    for step in rec.steps:
                        if step.step_id in affected and step.status == STEP_STATUS_COMPLETED:
                            step.status = STEP_STATUS_INVALIDATED
                            step.updated_at = utc_now_iso()
                rec.plan_change_notes.append(
                    f"v{rec.plan_version} 追加要求：{content.strip()}（受影响步骤：{','.join(affected) or '下一步生效'}）"
                )

            inst = TaskInstruction(
                instruction_id=f"inst-{uuid.uuid4().hex[:12]}",
                client_request_id=client_request_id,
                kind=kind,
                content=content.strip(),
                plan_version=rec.plan_version,
                applied_at_step=(invalidated_step_ids[0] if invalidated_step_ids else None),
                status="applied" if kind == "amend" else "pending",
            )
            rec.instructions.append(inst)
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec, inst

    def cancel_queued_instruction(self, task_id: str, *, user_id: str, instruction_id: str) -> TaskRecord:
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            inst = next((i for i in rec.instructions if i.instruction_id == instruction_id), None)
            if inst is None:
                raise TaskStoreError("排队指令不存在。")
            inst.status = "cancelled"
            rec.version += 1
            rec.updated_at = utc_now_iso()
            self._write_record(rec)
            return rec

    def prepare_step_retry(self, task_id: str, *, user_id: str, step_id: str) -> TaskRecord:
        """保留前置有效步骤，仅重置失败步骤及其下游依赖以创建新运行尝试（2.4）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            if not any(s.step_id == step_id for s in rec.steps):
                raise TaskStoreError(f"步骤 {step_id} 不存在。")
            affected = _collect_with_downstream(rec.steps, {step_id})
            for step in rec.steps:
                if step.step_id in affected:
                    step.status = STEP_STATUS_PENDING
                    step.error_message = None
                    step.updated_at = utc_now_iso()
            rec.status = TASK_STATUS_QUEUED
            rec.blocker = None
            rec.cancel_requested = False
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
            )
            rec.confirmations.append(ticket)
            rec.status = TASK_STATUS_WAITING_CONFIRMATION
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
    ) -> tuple[ConfirmationTicket, bool]:
        """单次消费确认票据：重复点击返回 (ticket, False)；对象/参数/权限变化使原确认失效（B5）。"""
        with self._locked():
            rec = self._read_record(task_id)
            if rec is None or rec.user_id != user_id:
                raise TaskNotFoundError("任务不存在或不属于当前用户。")
            ticket = next((c for c in rec.confirmations if c.confirmation_id == confirmation_id), None)
            if ticket is None:
                raise TaskStoreError("确认单不存在。")
            if ticket.status != "pending":
                return ticket, False

            # 对象、参数或权限发生变化时使原确认失效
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
                ticket.consumed_at = utc_now_iso()
                rec.blocker = "操作目标、参数或权限已变化，原确认已失效，需重新确认。"
                rec.version += 1
                rec.updated_at = utc_now_iso()
                self._write_record(rec)
                return ticket, False

            ticket.status = "confirmed" if approved else "rejected"
            ticket.consumed_at = utc_now_iso()
            rec.status = TASK_STATUS_QUEUED if approved else TASK_STATUS_CANCELLED
            rec.blocker = None if approved else "用户拒绝了待确认操作"
            rec.version += 1
            rec.updated_at = utc_now_iso()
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
        if rec.lease_token != lease_token:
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
