"""Phase F · Agno 2.7.3 AgentOS / 后台队列 / 调度器兼容性探测。

只读检查当前虚拟环境已安装的 Agno 模块与接口，不升级依赖、不修改数据库、
不启动外部中间件。用于向 /runtime/capabilities 和评估报告输出实测能力矩阵。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import importlib
from importlib.metadata import PackageNotFoundError, version
from typing import Any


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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def probe_agentos_compatibility() -> AgentOSCompatReport:
    """探测当前进程中 Agno 版本的 Team、AgentOS、持久队列与调度支持情况。"""
    try:
        agno_ver = version("agno")
    except PackageNotFoundError:
        agno_ver = "unknown"

    team_modes: list[str] = []
    try:
        from agno.team import TeamMode
        team_modes = [str(m.value) for m in TeamMode]
    except Exception:
        team_modes = []

    agent_os_present = _has_attr("agno.os", "AgentOS")
    schedule_poller_present = (
        _has_attr("agno.scheduler", "SchedulePoller")
        or _has_attr("agno.os.scheduler", "SchedulePoller")
        or _has_attr("agno.os", "SchedulePoller")
    )
    queue_config_present = (
        _has_attr("agno.os", "QueueConfig")
        or _has_attr("agno.os.config", "QueueConfig")
        or _has_attr("agno.run.queue", "QueueConfig")
    )

    mysql_scheduler_adapter_present = False
    try:
        mysql_mod = importlib.import_module("agno.db.mysql")
        mysql_cls = getattr(mysql_mod, "MySQLDb", None)
        if mysql_cls is not None:
            mysql_scheduler_adapter_present = all(
                hasattr(mysql_cls, method)
                for method in ("create_schedule", "claim_due_schedules")
            )
    except Exception:
        mysql_scheduler_adapter_present = False

    f1_background_api_present = False
    try:
        import inspect
        from agno.team import Team
        sig = inspect.signature(Team.arun)
        f1_background_api_present = "background" in sig.parameters
    except Exception:
        f1_background_api_present = False

    f2_durable_queue_supported = bool(agent_os_present and queue_config_present)
    f3_scheduler_supported = bool(schedule_poller_present and mysql_scheduler_adapter_present)

    notes: list[str] = []
    if f1_background_api_present:
        notes.append("当前版本 Team.arun 含 background 参数，可用于 F1 关页继续试验。")
    else:
        notes.append("当前版本未检测到 Team.arun(background=...) 入口。")
    if not f2_durable_queue_supported:
        notes.append("当前 Agno 版本未提供 QueueConfig 持久队列配置，F2 进程退出恢复保持未开放（先保留前台任务恢复）。")
    if not f3_scheduler_supported:
        notes.append("当前 Agno MySQL 适配器未检测到计划创建与到期领取方法，F3 调度器保持未开放（继续使用既有自动化/日报调度）。")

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
    )


def _has_attr(module_name: str, attr: str) -> bool:
    try:
        mod = importlib.import_module(module_name)
    except Exception:
        return False
    return hasattr(mod, attr)
