"""Phase A · 运行时版本、能力协商与功能开关单一事实来源。

提供：
1. 与 governance_routes 共享的 `parallel_mode_default` 与协作开关；
2. 普通已登录用户可读的最小能力契约 `build_runtime_capabilities`，不暴露主机路径、密钥、PID 或管理健康详情；
3. 按身份过滤可用操作，明确返回停用原因以便前端优雅回退。
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from daily_agent.config import load_config_file
from daily_agent.runtime_version import build_runtime_metadata
from daily_agent.services.agentos_compat import probe_agentos_compatibility
from daily_agent.stream_protocol import STREAM_PROTOCOL_VERSION
from daily_agent.web_assets import frontend_build_metadata


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class CollaborationFeatureFlags:
    """子智能体协作与规划的独立回退开关。"""

    team_collaboration: bool = True
    task_planning: bool = True
    auto_routing: bool = True
    parallel_readonly: bool = True
    agent_profiles: bool = True
    background_execution: bool = False
    durable_queue: bool = False
    scheduler: bool = False
    parallel_mode_default: str = "single_agent"  # single_agent | sequential_team | controlled_parallel
    max_parallel_readonly_members: int = 2

    @classmethod
    def from_runtime_config(cls) -> "CollaborationFeatureFlags":
        cfg = load_config_file().get("collaboration", {})
        if not isinstance(cfg, dict):
            cfg = {}
        raw_default = str(
            os.getenv("SB_AGENT_PARALLEL_MODE_DEFAULT")
            or cfg.get("parallel_mode_default")
            or "single_agent"
        ).strip()
        if raw_default not in {"single_agent", "sequential_team", "controlled_parallel"}:
            raw_default = "single_agent"
        max_parallel = int(cfg.get("max_parallel_readonly_members", 2) or 2)
        max_parallel = max(1, min(2, max_parallel))
        return cls(
            team_collaboration=_env_bool("SB_AGENT_TEAM_ENABLED", bool(cfg.get("team_collaboration", True))),
            task_planning=_env_bool("SB_AGENT_TASK_PLANNING_ENABLED", bool(cfg.get("task_planning", True))),
            auto_routing=_env_bool("SB_AGENT_AUTO_ROUTING_ENABLED", bool(cfg.get("auto_routing", True))),
            parallel_readonly=_env_bool("SB_AGENT_PARALLEL_READONLY_ENABLED", bool(cfg.get("parallel_readonly", True))),
            agent_profiles=_env_bool("SB_AGENT_PROFILES_ENABLED", bool(cfg.get("agent_profiles", True))),
            background_execution=_env_bool("SB_AGENT_BACKGROUND_ENABLED", bool(cfg.get("background_execution", False))),
            durable_queue=_env_bool("SB_AGENT_DURABLE_QUEUE_ENABLED", bool(cfg.get("durable_queue", False))),
            scheduler=_env_bool("SB_AGENT_SCHEDULER_ENABLED", bool(cfg.get("scheduler", False))),
            parallel_mode_default=raw_default,
            max_parallel_readonly_members=max_parallel,
        )


def current_parallel_mode_default(flags: CollaborationFeatureFlags | None = None) -> str:
    resolved = flags or CollaborationFeatureFlags.from_runtime_config()
    if resolved.parallel_mode_default == "controlled_parallel" and not resolved.parallel_readonly:
        return "single_agent"
    if resolved.parallel_mode_default == "sequential_team" and not resolved.team_collaboration:
        return "single_agent"
    return resolved.parallel_mode_default


def build_runtime_capabilities(
    *,
    user: Any,
    workspace_root: Path,
    frontend_dir: Path,
    flags: CollaborationFeatureFlags | None = None,
    has_team_runner: bool = True,
) -> dict[str, Any]:
    """构建 `GET /runtime/capabilities` 最小安全响应体。"""
    resolved_flags = flags or CollaborationFeatureFlags.from_runtime_config()
    compat = probe_agentos_compatibility()
    is_admin = bool(getattr(user, "is_owner", False)) or str(getattr(user, "role", "")).lower() in {"owner", "admin"}

    team_ready = bool(resolved_flags.team_collaboration and has_team_runner and "coordinate" in compat.team_modes)
    tasks_ready = bool(team_ready and resolved_flags.task_planning and "tasks" in compat.team_modes)
    parallel_ready = bool(tasks_ready and resolved_flags.parallel_readonly)
    auto_routing_ready = bool(team_ready and resolved_flags.auto_routing)
    profiles_ready = bool(resolved_flags.agent_profiles)
    f1_ready = bool(resolved_flags.background_execution and compat.f1_background_api_present)
    f2_ready = bool(resolved_flags.durable_queue and compat.f2_durable_queue_supported)
    f3_ready = bool(resolved_flags.scheduler and compat.f3_scheduler_supported)

    execution_modes = ["single", "workflow"]
    if team_ready:
        execution_modes.append("team_coordinate")
    if tasks_ready:
        execution_modes.append("team_tasks")
    if parallel_ready:
        execution_modes.append("team_parallel")

    disabled_reasons: dict[str, str] = {}
    if not team_ready:
        disabled_reasons["team_collaboration"] = (
            "管理员已关闭子智能体协作开关" if not resolved_flags.team_collaboration else "当前服务未注册原生 Team 执行器"
        )
    if not tasks_ready:
        disabled_reasons["task_planning"] = (
            "动态任务规划开关已关闭" if not resolved_flags.task_planning else "需先启用子智能体协作"
        )
    if not auto_routing_ready:
        disabled_reasons["auto_routing"] = "自动协作路由开关已关闭，仅支持手动选择协作模式"
    if not parallel_ready:
        disabled_reasons["parallel_readonly"] = (
            "受控并行开关已关闭，当前保持顺序协作" if not resolved_flags.parallel_readonly else "需先启用动态任务规划"
        )
    if not profiles_ready:
        disabled_reasons["agent_profiles"] = "智能体配置管理入口已关闭，内置角色仍可只读运行"
    if not f1_ready:
        disabled_reasons["background_execution"] = "后台关页继续（F1）处于独立试验阶段，默认未开放"
    if not f2_ready:
        if not compat.queue_config_present:
            disabled_reasons["durable_queue"] = (
                f"当前 Agno {compat.agno_version} 未提供持久队列（F2），进程退出恢复保持未开放"
            )
        elif not compat.f2_durable_queue_supported:
            disabled_reasons["durable_queue"] = (
                f"Agno {compat.agno_version} 已提供 QueueConfig 接口，但当前未配置独立持久队列后端或缺少依赖（F2），进程退出恢复保持未开放"
            )
        else:
            disabled_reasons["durable_queue"] = "管理员策略尚未开放持久队列（F2）"
    if not f3_ready:
        if not compat.f3_scheduler_supported:
            disabled_reasons["scheduler"] = (
                f"当前 Agno {compat.agno_version} MySQL 适配器未提供调度领取实现或缺少调度依赖（F3），请使用现有自动任务入口"
            )
        else:
            disabled_reasons["scheduler"] = "管理员策略尚未开放 Agno 通用调度（F3），请使用现有自动任务入口"

    allowed_prefs = ["auto", "single"]
    if team_ready:
        allowed_prefs.append("team")

    status_label = "collaboration_ready" if team_ready else "single_agent_only"
    status_message = (
        "协作可用 · 支持多成员核对与任务规划"
        if tasks_ready
        else ("协作可用 · 支持顺序多成员核对" if team_ready else "当前服务仅支持单智能体与固定工作流")
    )

    return {
        "protocol_version": STREAM_PROTOCOL_VERSION,
        "status": status_label,
        "status_message": status_message,
        "frontend_build": frontend_build_metadata(frontend_dir),
        "backend_build": build_runtime_metadata(workspace_root),
        "parallel_mode_default": current_parallel_mode_default(resolved_flags),
        "max_parallel_readonly_members": resolved_flags.max_parallel_readonly_members if parallel_ready else 1,
        "execution_modes": execution_modes,
        "allowed_execution_preferences": allowed_prefs,
        "features": {
            "team_collaboration": team_ready,
            "task_planning": tasks_ready,
            "auto_routing": auto_routing_ready,
            "parallel_readonly": parallel_ready,
            "agent_profiles": profiles_ready,
            "agent_profiles_manage": bool(profiles_ready and is_admin),
            "background_execution": f1_ready,
            "durable_queue": f2_ready,
            "scheduler": f3_ready,
        },
        "disabled_reasons": disabled_reasons,
        "agentos_compat": {
            "agno_version": compat.agno_version,
            "queue_config_present": compat.queue_config_present,
            "queue_config_source": compat.queue_config_source,
            "sqlalchemy_installed": compat.sqlalchemy_installed,
            "croniter_installed": compat.croniter_installed,
            "mysql_scheduler_adapter_present": compat.mysql_scheduler_adapter_present,
            "mysql_durable_queue_adapter_present": compat.mysql_durable_queue_adapter_present,
            "durable_queue_configured": compat.durable_queue_configured,
            "f1_background_available": f1_ready,
            "f2_durable_queue_available": f2_ready,
            "f3_scheduler_available": f3_ready,
            "notes": compat.notes,
        },
    }
