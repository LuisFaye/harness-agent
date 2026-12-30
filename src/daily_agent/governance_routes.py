"""阶段 5 质量与费用看板、隔离能力状态与脱敏审计 REST 路由（/governance）。

权限边界（5.2.4）：
- 管理员（role == "owner" / "admin"）可查看全量运行聚合看板与完整脱敏审计日志；
- 普通用户仅查看本人获授权的运行统计与个人审计记录。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable

from fastapi import Depends, FastAPI

from daily_agent.auth_dependencies import require_user
from daily_agent.services.runtime_capabilities import (
    CollaborationFeatureFlags,
    current_parallel_mode_default,
)
from daily_agent.task_store import TaskStore
from daily_agent.tool_governance import IsolationConfig, IsolationEnvironmentGuard, ToolGovernanceManager


def register_governance_routes(
    app: FastAPI,
    *,
    require_user_dep: Callable[..., Any] = require_user,
    task_store_factory: Callable[[], TaskStore] | None = None,
    governance_manager: ToolGovernanceManager | None = None,
    isolation_guard: IsolationEnvironmentGuard | None = None,
    collaboration_flags: CollaborationFeatureFlags | None = None,
) -> None:
    gov = governance_manager or ToolGovernanceManager()
    iso = isolation_guard or IsolationEnvironmentGuard(IsolationConfig())

    def _task_store() -> TaskStore:
        resolved = task_store_factory() if task_store_factory else None
        return resolved if resolved is not None else TaskStore()

    def _is_admin(user: Any) -> bool:
        if bool(getattr(user, "is_owner", False)):
            return True
        role = str(getattr(user, "role", "") or "").lower()
        return role in {"owner", "admin"}

    @app.get("/governance/dashboard", tags=["governance"], summary="质量、费用与失败阶段聚合看板（按身份过滤）")
    def get_governance_dashboard(user=Depends(require_user_dep)) -> dict[str, Any]:
        is_admin = _is_admin(user)
        store = _task_store()
        # 普通用户全量聚合本人任务（不再静默截断为最近 100 条）；管理员聚合全量任务（R03）
        all_tasks = store.list_all_tasks(user_id=None if is_admin else user.id)

        by_status: dict[str, int] = defaultdict(int)
        by_failure_stage: dict[str, int] = defaultdict(int)
        total_tokens = 0
        any_token_usage = False
        completed = 0
        for t in all_tasks:
            by_status[t.status] += 1
            used_tok = int(t.budget.used_tokens or 0)
            if used_tok > 0:
                any_token_usage = True
                total_tokens += used_tok
            if t.status == "completed":
                completed += 1
            elif t.status in {"failed", "needs_verification"}:
                failed_step = next((s.step_id for s in t.steps if s.status in {"failed", "needs_verification"}), "unknown")
                by_failure_stage[failed_step] += 1

        total = len(all_tasks)
        return {
            "scope": "all_users_admin" if is_admin else "current_user_only",
            "scope_description": "全部用户的全量任务记录" if is_admin else "当前用户的全部任务记录",
            "time_window": "all_time",
            "truncated": False,
            "total_tasks": total,
            "completed_tasks": completed,
            "completion_rate": round(completed / total, 4) if total else 0.0,
            "total_tokens": total_tokens,
            "tokens_status": "recorded" if any_token_usage else "unknown",
            "estimated_cost_usd": "unknown",
            "status_breakdown": dict(by_status),
            "failure_stage_breakdown": dict(by_failure_stage),
            "isolation": iso.capability_status(),
            "parallel_mode_default": current_parallel_mode_default(collaboration_flags),
        }

    @app.get("/governance/audit", tags=["governance"], summary="脱敏治理审计记录（普通用户仅本人，管理员全量）")
    def get_governance_audit(user=Depends(require_user_dep)) -> dict[str, Any]:
        entries = gov.list_audit_entries(user_id=user.id, is_admin=_is_admin(user))
        return {"items": entries, "total": len(entries)}
