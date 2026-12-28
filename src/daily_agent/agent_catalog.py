"""仅在同一次 Agent 构建中共享目录。实例返回后，执行前的权限复核必须重新读盘。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from time import perf_counter
import logging

from daily_agent.skill_catalog import SkillCatalog, SkillRecord
from daily_agent.tool_registry import ToolRegistry
from daily_agent.capability_models import ToolDefinition

logger = logging.getLogger(__name__)


class _BuildCatalog:
    @cached_property
    def skills(self) -> list[SkillRecord]:
        return SkillCatalog().list_skills()

    @cached_property
    def definitions(self) -> list[ToolDefinition]:
        from daily_agent.mcp_runtime import get_mcp_runtime

        return ToolRegistry().list_tools(
            connected_server_ids=get_mcp_runtime().connected_server_ids(),
            skill_records=self.skills,
        )


_current: ContextVar[_BuildCatalog | None] = ContextVar("agent_build_catalog", default=None)


@contextmanager
def building_agent():
    token = _current.set(_BuildCatalog())
    start = perf_counter()
    try:
        yield
    finally:
        _current.reset(token)
        logger.info("agent build duration_ms=%.1f", (perf_counter() - start) * 1000)


def list_enabled_skill_records() -> list[SkillRecord]:
    catalog = _current.get() or _BuildCatalog()
    return [item for item in catalog.skills if item.status == "enabled" and not item.error_message]


def build_definitions() -> list[ToolDefinition] | None:
    catalog = _current.get()
    return catalog.definitions if catalog is not None else None
