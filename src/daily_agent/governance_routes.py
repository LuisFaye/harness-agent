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
from daily_agent.task_store import TaskStore
from daily_agent.tool_governance import IsolationConfig, IsolationEnvironmentGuard, ToolGovernanceManager


def register_governance_routes(
    app: FastAPI,
    *,
    require_user_dep: Callable[..., Any] = require_user,
    task_store_factory: Callable[[], TaskStore] | None = None,
    governance_manager: ToolGovernanceManager | None = None,
    isolation_guard: IsolationEnvironmentGuard | None = None,
) -> None:
    gov = governance_manager or ToolGovernanceManager()
    iso = isolation_guard or IsolationEnvironmentGuard(IsolationConfig())

    def _task_store() -> TaskStore:
        return task_store_factory() if task_store_factory else TaskStore()

    def _is_admin(user: Any) -> bool:
        role = str(getattr(user, "role", "") or "").lower()
        return role in {"owner", "admin"}

    @app.get("/governance/dashboard", tags=["governance"], summary="质量、费用与失败阶段聚合看板（按身份过滤）")
    def get_governance_dashboard(user=Depends(require_user_dep)) -> dict[str, Any]:
        is_admin = _is_admin(user)
        store = _task_store()
        # 普通用户只聚合本人任务；管理员可看全量
        if is_admin:
            all_tasks = []
            if store.records_dir.is_dir():
                for path in store.records_dir.glob("*.json"):
                    rec = store._read_path(path)
                    if rec is not None:
                        all_tasks.append(rec)
        else:
            all_tasks = store.list_tasks(user_id=user.id, limit=100)

        by_status: dict[str, int] = defaultdict(int)
        by_failure_stage: dict[str, int] = defaultdict(int)
        total_tokens = 0
        completed = 0
        for t in all_tasks:
            by_status[t.status] += 1
            total_tokens += int(t.budget.used_tokens or 0)
            if t.status == "completed":
                completed += 1
            elif t.status in {"failed", "needs_verification"}:
                failed_step = next((s.step_id for s in t.steps if s.status in {"failed", "needs_verification"}), "unknown")
                by_failure_stage[failed_step] += 1

        total = len(all_tasks)
        return {
            "scope": "all_users_admin" if is_admin else "current_user_only",
            "total_tasks": total,
            "completed_tasks": completed,
            "completion_rate": round(completed / total, 4) if total else 0.0,
            "total_tokens": total_tokens,
            "estimated_cost_usd": "unknown",
            "status_breakdown": dict(by_status),
            "failure_stage_breakdown": dict(by_failure_stage),
            "isolation": iso.capability_status(),
            "parallel_mode_default": "single_agent",
        }

    @app.get("/governance/audit", tags=["governance"], summary="脱敏治理审计记录（普通用户仅本人，管理员全量）")
    def get_governance_audit(user=Depends(require_user_dep)) -> dict[str, Any]:
        entries = gov.list_audit_entries(user_id=user.id, is_admin=_is_admin(user))
        return {"items": entries, "total": len(entries)}
