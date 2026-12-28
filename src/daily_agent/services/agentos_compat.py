"""Phase F · Agno AgentOS / 后台队列 / 调度器分层兼容性探测。

只读检查当前虚拟环境已安装的 Agno 模块、可选依赖、存储适配器具体实现与部署配置，
不升级依赖、不修改数据库、不启动外部中间件。用于向 /runtime/capabilities 和评估报告输出分层能力矩阵。
"""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
import importlib
import importlib.util
from pathlib import Path
import os
from typing import Any

from daily_agent.runtime_version import get_agno_version


@dataclass(frozen=True)
class AgentOSCompatReport:
    agno_version: str
    team_modes: list[str]
    agent_os_present: bool
    schedule_poller_present: bool
    queue_config_present: bool
    mysql_scheduler_adapter_present: bool
    f1_background_api_present: bool
    f2_durable_queue_supported: bool
    f3_scheduler_supported: bool
    notes: list[str]
    # 分层诊断字段（00.2.6）：区分包存在、可选依赖、适配器具体覆写与部署配置
    sqlalchemy_installed: bool = False
    croniter_installed: bool = False
    redis_installed: bool = False
    mysql_durable_queue_adapter_present: bool = False
    durable_queue_configured: bool = False
    scheduler_configured: bool = False
    queue_config_source: str | None = None
    mysql_import_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def probe_agentos_compatibility() -> AgentOSCompatReport:
    """分层探测当前进程中 Agno 版本的 Team、AgentOS、持久队列与调度支持情况。"""
    agno_ver = get_agno_version() or "unknown"

    team_modes: list[str] = []
    try:
        from agno.team import TeamMode
        team_modes = [str(m.value) for m in TeamMode]
    except Exception:
        team_modes = []

    agent_os_present = _has_attr("agno.os", "AgentOS")
    schedule_poller_present = (
        _has_attr("agno.scheduler", "SchedulePoller")
        or _has_attr("agno.scheduler.poller", "SchedulePoller")
        or _has_attr("agno.os.scheduler", "SchedulePoller")
        or _has_attr("agno.os", "SchedulePoller")
    )

    queue_config_source: str | None = None
    for mod_name in ("agno.job_queue", "agno.job_queue.config", "agno.os", "agno.os.config", "agno.run.queue"):
        if _has_attr(mod_name, "QueueConfig"):
            queue_config_source = f"{mod_name}.QueueConfig"
            break
    queue_config_present = queue_config_source is not None

    sqlalchemy_installed = _is_module_available("sqlalchemy")
    croniter_installed = _is_module_available("croniter")
    redis_installed = _is_module_available("redis")

    # 区分“缺依赖导致导入失败”与“适配器实际未覆写对应方法”（禁止凭 BaseDb 继承桩误判）
    mysql_import_error: str | None = None
    try:
        importlib.import_module("agno.db.mysql")
    except Exception as exc:
        mysql_import_error = f"{type(exc).__name__}: {exc}"

    mysql_own_methods = _inspect_agno_class_own_methods("db/mysql/mysql.py", "MySQLDb")
    mysql_scheduler_adapter_present = (
        "create_schedule" in mysql_own_methods
        and (
            "claim_due_schedule" in mysql_own_methods
            or "claim_due_schedules" in mysql_own_methods
        )
    )
    mysql_durable_queue_adapter_present = {
        "enqueue_job",
        "claim_job",
    } <= mysql_own_methods

    durable_queue_configured = bool(
        str(os.getenv("SB_AGENT_DURABLE_QUEUE_DSN") or "").strip()
    )
    scheduler_configured = bool(
        str(os.getenv("SB_AGENT_AGNO_SCHEDULER_DSN") or "").strip()
    )

    f1_background_api_present = False
    try:
        import inspect
        from agno.team import Team
        sig = inspect.signature(Team.arun)
        f1_background_api_present = "background" in sig.parameters
    except Exception:
        f1_background_api_present = False

    # F2/F3 需同时满足：接口存在 + 可选依赖齐全 + 受支持后端已配置（或适配器实际实现）
    f2_durable_queue_supported = bool(
        agent_os_present
        and queue_config_present
        and sqlalchemy_installed
        and durable_queue_configured
    )
    f3_scheduler_supported = bool(
        schedule_poller_present
        and sqlalchemy_installed
        and croniter_installed
        and (mysql_scheduler_adapter_present or scheduler_configured)
    )

    notes: list[str] = []
    if f1_background_api_present:
        notes.append(f"Agno {agno_ver} Team.arun 含 background 参数，可用于 F1 关页继续试验。")
    else:
        notes.append(f"Agno {agno_ver} 未检测到 Team.arun(background=...) 入口。")

    if not queue_config_present:
        notes.append(f"Agno {agno_ver} 未提供 QueueConfig 持久队列配置，F2 进程退出恢复保持未开放。")
    elif not f2_durable_queue_supported:
        reasons: list[str] = []
        if not sqlalchemy_installed:
            reasons.append("缺少可选依赖 sqlalchemy")
        if not mysql_durable_queue_adapter_present:
            reasons.append("MySQLDb 未实现队列存储契约")
        if not durable_queue_configured:
            reasons.append("未配置独立的 Postgres/Redis 持久队列后端")
        notes.append(
            f"Agno {agno_ver} 已提供 {queue_config_source}，但当前环境{'、'.join(reasons)}，F2 保持未开放（先复用项目既有 TaskStore）。"
        )

    if not f3_scheduler_supported:
        reasons = []
        if not mysql_scheduler_adapter_present:
            reasons.append("MySQLDb 未覆写 create_schedule/claim_due_schedule")
        if not sqlalchemy_installed:
            reasons.append("缺少 sqlalchemy")
        if not croniter_installed:
            reasons.append("缺少 croniter")
        if not scheduler_configured:
            reasons.append("未配置独立 Agno 调度数据库")
        notes.append(
            f"Agno {agno_ver} 调度器当前不可直接用于 MySQL（{'、'.join(reasons)}），F3 保持未开放（继续使用既有自动化/日报调度）。"
        )

    return AgentOSCompatReport(
        agno_version=agno_ver,
        team_modes=team_modes,
        agent_os_present=agent_os_present,
        schedule_poller_present=schedule_poller_present,
        queue_config_present=queue_config_present,
        mysql_scheduler_adapter_present=mysql_scheduler_adapter_present,
        f1_background_api_present=f1_background_api_present,
        f2_durable_queue_supported=f2_durable_queue_supported,
        f3_scheduler_supported=f3_scheduler_supported,
        notes=notes,
        sqlalchemy_installed=sqlalchemy_installed,
        croniter_installed=croniter_installed,
        redis_installed=redis_installed,
        mysql_durable_queue_adapter_present=mysql_durable_queue_adapter_present,
        durable_queue_configured=durable_queue_configured,
        scheduler_configured=scheduler_configured,
        queue_config_source=queue_config_source,
        mysql_import_error=mysql_import_error,
    )


def _has_attr(module_name: str, attr: str) -> bool:
    try:
        mod = importlib.import_module(module_name)
    except Exception:
        return False
    return hasattr(mod, attr)


def _is_module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


def _inspect_agno_class_own_methods(rel_path: str, class_name: str) -> set[str]:
    """静态检查 Agno 子类自身定义的方法，不把 BaseDb 继承桩算作具体实现。"""
    try:
        import agno
        target = Path(agno.__file__).parent / rel_path
        if not target.is_file():
            return set()
        tree = ast.parse(target.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                return {
                    n.name
                    for n in node.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
    except Exception:
        return set()
    return set()
