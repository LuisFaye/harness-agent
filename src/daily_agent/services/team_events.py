"""Phase B/C/D · Agno Team 事件到 NDJSON 2.0 业务事件的单一分发适配器。

所有 Team 与成员事件统一映射为标准 `trace_updated`（持久化）与 `status_updated`（短时进度），
保证：
1. 外层 run_id 保持父业务运行编号，成员编号与尝试代次放在 `trace.details`；
2. `member_tool` 以 `(task_id, step_id, member_run_id, attempt_no, tool_call_id)` 唯一标识，
   避免并发同名工具碰撞，也避免钩子与框架事件重复计数；
3. 严禁把模型隐式推理、内部提示、原始鉴权信息或跨成员隐私正文写入公共事件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Any, Callable


EmitTraceFn = Callable[[dict[str, Any]], None]
EmitStatusFn = Callable[[dict[str, Any]], None]


def sanitize_event_text(text: Any, *, max_len: int = 240) -> str:
    raw = " ".join(str(text or "").split())
    if len(raw) > max_len:
        return raw[:max_len] + "…"
    return raw


@dataclass
class TeamEventDispatcher:
    """单父运行内的线程安全协作事件分发器。"""

    run_id: str
    task_id: str
    goal_summary: str
    plan_version: int = 1
    emit_trace: EmitTraceFn | None = None
    emit_status: EmitStatusFn | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _seen_tool_keys: set[str] = field(default_factory=set)
    _emitted_traces: list[dict[str, Any]] = field(default_factory=list)
    _completed_steps: list[str] = field(default_factory=list)

    @property
    def emitted_traces(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._emitted_traces)

    def _dispatch_trace(
        self,
        *,
        key: str,
        stage: str,
        status: str,
        title: str,
        summary: str,
        details: dict[str, Any],
    ) -> dict[str, Any]:
        trace = {
            "key": key,
            "stage": stage,
            "status": status,
            "title": sanitize_event_text(title, max_len=120),
            "summary": sanitize_event_text(summary, max_len=240),
            "details": {
                "task_id": self.task_id,
                "plan_version": self.plan_version,
                **details,
            },
        }
        with self._lock:
            self._emitted_traces.append(trace)
        if self.emit_trace is not None:
            self.emit_trace(trace)
        return trace

    def _dispatch_status(
        self,
        *,
        phase: str,
        current_action: str,
        blocker: str | None = None,
        next_action: str | None = None,
        tool_calls: int = 0,
        tool_call_limit: int = 12,
    ) -> None:
        if self.emit_status is None:
            return
        with self._lock:
            completed = list(self._completed_steps)
        state = {
            "task_id": self.task_id,
            "run_id": self.run_id,
            "goal_summary": sanitize_event_text(self.goal_summary, max_len=160),
            "phase": phase,
            "current_action": sanitize_event_text(current_action, max_len=160),
            "completed_steps": completed,
            "evidence_summaries": [],
            "active_constraints": [],
            "blocker": blocker,
            "next_action": next_action,
            "budget": {
                "tool_calls": tool_calls,
                "tool_call_limit": max(1, tool_call_limit),
            },
            "updated_at": None,
        }
        self.emit_status(state)

    def emit_team_started(self, *, framework_run_id: str, team_mode: str, route_reason: str) -> None:
        self._dispatch_trace(
            key=f"team:{self.task_id}:v{self.plan_version}:started",
            stage="team_started",
            status="running",
            title="已启动多智能体协作",
            summary=route_reason or f"模式：{team_mode}",
            details={
                "framework_run_id": framework_run_id,
                "team_mode": team_mode,
                "route_reason": sanitize_event_text(route_reason, max_len=180),
            },
        )
        self._dispatch_status(phase="executing", current_action=f"正在以 {team_mode} 模式协作拆解任务")

    def emit_plan_iteration(self, *, iteration: int, framework_run_id: str) -> None:
        self._dispatch_trace(
            key=f"team:{self.task_id}:v{self.plan_version}:iter:{iteration}",
            stage="plan_iteration",
            status="running",
            title=f"协作计划第 {iteration} 轮",
            summary=f"进入第 {iteration} 轮任务协调",
            details={"iteration": iteration, "framework_run_id": framework_run_id},
        )

    def emit_plan_step(
        self,
        *,
        step_id: str,
        title: str,
        status: str,
        assigned_member: str | None = None,
        depends_on: list[str] | None = None,
        framework_task_id: str | None = None,
        deliverable: str = "",
    ) -> None:
        if status == "completed":
            with self._lock:
                if title not in self._completed_steps:
                    self._completed_steps.append(title)
        self._dispatch_trace(
            key=f"step:{self.task_id}:v{self.plan_version}:{step_id}",
            stage="plan_step",
            status=status,
            title=title,
            summary=f"负责人：{assigned_member or '待分配'}" + (f" · 依赖：{','.join(depends_on)}" if depends_on else ""),
            details={
                "step_id": step_id,
                "assigned_member": assigned_member,
                "depends_on": list(depends_on or []),
                "framework_task_id": framework_task_id,
                "deliverable": sanitize_event_text(deliverable, max_len=120),
            },
        )

    def emit_plan_snapshot(self, *, steps: list[dict[str, Any]]) -> None:
        self._dispatch_trace(
            key=f"plan:{self.task_id}:v{self.plan_version}:snapshot:{len(steps)}",
            stage="plan_snapshot",
            status="running",
            title=f"计划快照 v{self.plan_version}",
            summary=f"共 {len(steps)} 个协作步骤",
            details={
                "steps": [
                    {
                        "step_id": s.get("step_id"),
                        "title": s.get("title"),
                        "status": s.get("status"),
                        "assigned_member": s.get("assigned_member"),
                        "depends_on": list(s.get("depends_on") or []),
                    }
                    for s in steps
                ]
            },
        )

    def emit_member_assigned(
        self,
        *,
        step_id: str,
        member_instance_id: str,
        member_run_id: str,
        display_name: str,
        role: str,
        profile_id: str,
        profile_revision: int,
        attempt_no: int,
        scope_summary: str,
        framework_task_id: str | None = None,
    ) -> None:
        self._dispatch_trace(
            key=f"member:{self.task_id}:{step_id}:{member_run_id}:a{attempt_no}:assigned",
            stage="member_assigned",
            status="running",
            title=f"已分配 {display_name}",
            summary=scope_summary or f"准备执行 {step_id}",
            details={
                "step_id": step_id,
                "member_instance_id": member_instance_id,
                "member_run_id": member_run_id,
                "display_name": display_name,
                "role": role,
                "profile_id": profile_id,
                "profile_revision": profile_revision,
                "attempt_no": attempt_no,
                "scope_summary": sanitize_event_text(scope_summary, max_len=160),
                "framework_task_id": framework_task_id,
            },
        )

    def emit_member_started(
        self,
        *,
        step_id: str,
        member_instance_id: str,
        member_run_id: str,
        display_name: str,
        role: str,
        attempt_no: int,
        scope_summary: str,
    ) -> None:
        self._dispatch_trace(
            key=f"member:{self.task_id}:{step_id}:{member_run_id}:a{attempt_no}:started",
            stage="member_started",
            status="running",
            title=f"{display_name} 开始工作",
            summary=scope_summary or "正在核对授权资料",
            details={
                "step_id": step_id,
                "member_instance_id": member_instance_id,
                "member_run_id": member_run_id,
                "display_name": display_name,
                "role": role,
                "attempt_no": attempt_no,
                "scope_summary": sanitize_event_text(scope_summary, max_len=160),
            },
        )
        self._dispatch_status(phase="executing", current_action=f"{display_name} 正在核对：{scope_summary or step_id}")

    def emit_member_tool(
        self,
        *,
        step_id: str,
        member_run_id: str,
        display_name: str,
        attempt_no: int,
        tool_call_id: str,
        tool_name: str,
        status: str,
        summary: str,
        evidence_refs: list[str] | None = None,
        total_tool_calls: int = 0,
        tool_call_limit: int = 12,
    ) -> bool:
        """发送成员工具调用事件，对相同 `(step_id, member_run_id, attempt_no, tool_call_id, status)` 去重。"""
        dedupe_key = f"{self.task_id}:{step_id}:{member_run_id}:a{attempt_no}:{tool_call_id}:{status}"
        with self._lock:
            if dedupe_key in self._seen_tool_keys:
                return False
            self._seen_tool_keys.add(dedupe_key)

        self._dispatch_trace(
            key=f"{step_id}:a{attempt_no}:{member_run_id}:{tool_call_id}",
            stage="member_tool",
            status=status,
            title=f"{display_name} · {tool_name}",
            summary=summary,
            details={
                "step_id": step_id,
                "member_run_id": member_run_id,
                "display_name": display_name,
                "attempt_no": attempt_no,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "evidence_refs": list(evidence_refs or []),
            },
        )
        self._dispatch_status(
            phase="executing",
            current_action=f"{display_name}：{summary}",
            tool_calls=total_tool_calls,
            tool_call_limit=tool_call_limit,
        )
        return True

    def emit_member_result(
        self,
        *,
        step_id: str,
        member_instance_id: str,
        member_run_id: str,
        display_name: str,
        role: str,
        attempt_no: int,
        state: str,
        summary: str,
        evidence_refs: list[str],
        missing: list[str] | None = None,
        usage: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> None:
        self._dispatch_trace(
            key=f"member:{self.task_id}:{step_id}:{member_run_id}:a{attempt_no}:result",
            stage="member_result",
            status="completed" if state in {"completed", "pending_review"} else state,
            title=f"{display_name} {'已提交依据' if state in {'completed', 'pending_review'} else '未通过'}",
            summary=summary or (error_message or state),
            details={
                "step_id": step_id,
                "member_instance_id": member_instance_id,
                "member_run_id": member_run_id,
                "display_name": display_name,
                "role": role,
                "attempt_no": attempt_no,
                "member_state": state,
                "evidence_refs": list(evidence_refs),
                "missing": list(missing or []),
                "usage": dict(usage) if isinstance(usage, dict) else None,
                "error_message": sanitize_event_text(error_message, max_len=200) if error_message else None,
            },
        )

    def emit_verification(
        self,
        *,
        passed: bool,
        summary: str,
        defects: list[str] | None = None,
        verified_evidence_count: int = 0,
    ) -> None:
        self._dispatch_trace(
            key=f"verify:{self.task_id}:v{self.plan_version}",
            stage="verification",
            status="completed" if passed else "failed",
            title="S6 独立验收" + ("通过" if passed else "未通过"),
            summary=summary,
            details={
                "passed": passed,
                "defects": list(defects or []),
                "verified_evidence_count": verified_evidence_count,
            },
        )
        self._dispatch_status(
            phase="completed" if passed else "failed",
            current_action=summary,
            blocker=None if passed else ("; ".join(defects or []) or summary),
        )
