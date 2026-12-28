"""测试 Codex 风格工具执行权限模式（ask / auto_edit / full_access）与多智能体显式路由。"""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import MagicMock

from daily_agent.agent import (
    PERMISSION_MODE_ASK,
    PERMISSION_MODE_AUTO_EDIT,
    PERMISSION_MODE_FULL_ACCESS,
    apply_permission_mode_to_tools,
    normalize_permission_mode,
    tool_auto_approved_by_permission_mode,
)
from daily_agent.react_runner import AgentLoopRunner
from daily_agent.services.agent_service import AskService
from daily_agent.services.task_routing import classify_chat_request
from daily_agent.session_api_models import AskRequest
from daily_agent.skill_catalog import SkillRecord
from daily_agent.skill_gateway import SkillRouteMatch
from daily_agent.skill_runtime import SKILL_STATUS_NEEDS_CONFIRMATION, SKILL_STATUS_SUCCESS, SkillRunResult
from daily_agent.skill_slot_filling import SlotFillingResult


@dataclass
class _FakeTool:
    name: str
    requires_confirmation: bool


def test_normalize_permission_mode_falls_back_to_ask():
    assert normalize_permission_mode(None) == PERMISSION_MODE_ASK
    assert normalize_permission_mode("auto_edit") == PERMISSION_MODE_AUTO_EDIT
    assert normalize_permission_mode("full_access") == PERMISSION_MODE_FULL_ACCESS
    assert normalize_permission_mode("unknown") == PERMISSION_MODE_ASK


def test_apply_permission_mode_to_tools_respects_each_level():
    def _sample_tools():
        return [
            _FakeTool(name="workspace_write_file", requires_confirmation=True),
            _FakeTool(name="agent_browser", requires_confirmation=True),
            _FakeTool(name="shell_execute", requires_confirmation=True),
            _FakeTool(name="db_prod_execute_sql", requires_confirmation=True),
            _FakeTool(name="workspace_read_file", requires_confirmation=False),
        ]

    # ask 模式：保留全部确认标记
    ask_tools = {t.name: t.requires_confirmation for t in apply_permission_mode_to_tools(_sample_tools(), "ask")}
    assert ask_tools == {
        "workspace_write_file": True,
        "agent_browser": True,
        "shell_execute": True,
        "db_prod_execute_sql": True,
        "workspace_read_file": False,
    }

    # auto_edit 模式：工作区/浏览器/产物/Git 自动放行，Shell 与数据库写入仍需确认
    auto_edit_tools = {
        t.name: t.requires_confirmation for t in apply_permission_mode_to_tools(_sample_tools(), "auto_edit")
    }
    assert auto_edit_tools == {
        "workspace_write_file": False,
        "agent_browser": False,
        "shell_execute": True,
        "db_prod_execute_sql": True,
        "workspace_read_file": False,
    }

    # full_access 模式：已授权工具全部免确认
    full_tools = {
        t.name: t.requires_confirmation for t in apply_permission_mode_to_tools(_sample_tools(), "full_access")
    }
    assert all(flag is False for flag in full_tools.values())


def test_apply_permission_mode_works_with_real_agno_function():
    from agno.tools.function import Function

    fn = Function(
        name="agent_browser",
        description="browser tool",
        parameters={"type": "object", "properties": {}},
        entrypoint=lambda: "ok",
        skip_entrypoint_processing=True,
        requires_confirmation=True,
    )

    adjusted_auto = apply_permission_mode_to_tools([fn], "auto_edit")
    assert adjusted_auto[0].requires_confirmation is False
    # 原始对象不被原地污染
    assert fn.requires_confirmation is True

    adjusted_full = apply_permission_mode_to_tools([fn], "full_access")
    assert adjusted_full[0].requires_confirmation is False
    assert fn.requires_confirmation is True


def test_ask_request_accepts_permission_mode_with_safe_default():
    default_req = AskRequest(query="hello")
    assert default_req.permission_mode == "ask"

    auto_req = AskRequest(query="hello", permission_mode="auto_edit")
    assert auto_req.permission_mode == "auto_edit"

    full_req = AskRequest(query="hello", permission_mode="full_access")
    assert full_req.permission_mode == "full_access"


def test_react_runner_forwards_permission_mode_to_agent_factory():
    captured_kwargs: dict = {}

    class _FakeAgent:
        output_schema = None

        def run(self, query, **kwargs):
            class _Event:
                event = "run_completed"
                content = "已完成"

            return iter([_Event()])

    def fake_factory(**kwargs):
        captured_kwargs.update(kwargs)
        return _FakeAgent()

    runner = AgentLoopRunner(agent_factory=fake_factory)
    result = runner.run(
        query="帮我把文件写入工作区",
        user_id="u1",
        session_id="s1",
        permission_mode="full_access",
    )

    assert result.status == "success"
    assert captured_kwargs.get("permission_mode") == "full_access"


def test_ask_service_skips_skill_confirmation_when_permission_mode_allows(monkeypatch):
    from daily_agent.context import PromptMessageContext
    context = MagicMock()
    context.return_value.build_prompt_message_context.return_value = PromptMessageContext("", [], "test", 0)
    monkeypatch.setattr("daily_agent.agent.MySQLContextBuilder", context)

    skill = SkillRecord(
        name="agent-browser",
        tool_name="agent_browser",
        description="浏览器操作",
        status="enabled",
        source="workspace",
        path="/tmp/agent-browser",
        tools=("agent_browser",),
        requires_confirmation=True,
        interaction_mode="command",
    )

    class _StubGateway:
        def document_skill_context(self, query: str) -> str:
            return ""

        def resolve(self, *, query: str, user_id: str, session_id: str):
            return SkillRouteMatch(
                skill=skill,
                route_type="explicit",
                routed_inputs={"action": "open", "url": "https://example.com"},
            )

    class _StubSlotFiller:
        def fill(self, **kwargs):
            return SlotFillingResult(
                inputs={"action": "open", "url": "https://example.com"},
                missing_info=[],
            )

    runtime_calls: list[dict] = []

    class _StubSkillRuntime:
        def run(self, **kwargs):
            runtime_calls.append(kwargs)
            return SkillRunResult(
                status=SKILL_STATUS_SUCCESS,
                response_text="浏览器已打开页面",
                stop_reason="完成",
                inputs=kwargs.get("inputs") or {},
                clear_session=True,
            )

    class _StubSessionStore:
        def __init__(self) -> None:
            self.upserts: list[dict] = []

        def upsert(self, **kwargs):
            self.upserts.append(kwargs)

        def clear(self, **kwargs):
            return True

    session_store = _StubSessionStore()
    service = AskService(
        skill_gateway=_StubGateway(),
        store_factory=MagicMock(),
        skill_slot_filler=_StubSlotFiller(),
        skill_runtime=_StubSkillRuntime(),
        skill_session_store=session_store,
        memory_extractor=lambda *args, **kwargs: [],
    )
    # 避免访问 MySQL
    service._safe_add_history = lambda **kwargs: None
    service._safe_client_context = lambda *args, **kwargs: ""
    service._safe_response_constraints = lambda **kwargs: (None, None, None)

    # ask 模式：暂停等待确认
    res_ask = service.run(query="/agent-browser open https://example.com", permission_mode="ask")
    assert res_ask.execution.status == SKILL_STATUS_NEEDS_CONFIRMATION
    assert len(runtime_calls) == 0

    # auto_edit 模式：agent_browser 自动放行
    assert tool_auto_approved_by_permission_mode("agent_browser", "auto_edit") is True
    res_auto = service.run(query="/agent-browser open https://example.com", permission_mode="auto_edit")
    assert res_auto.execution.status == SKILL_STATUS_SUCCESS
    assert len(runtime_calls) == 1
    assert runtime_calls[0]["state"]["confirmation_received"] is True


def test_task_routing_does_not_misroute_tutorial_into_risk_review_team():
    # 教程编写请求不应被硬塞进“资料检索员 + 独立审查员（方案风险评审）”模板
    tutorial = classify_chat_request(
        query="给我一个figma教程，从零开始，包括有哪些技巧，用多智能体去做",
        attachments=[],
    )
    assert tutorial.route == "single"

    # 真正的多智能体多视角调研/方案评审仍正常路由到 Team
    review = classify_chat_request(
        query="请用多智能体从架构与安全角度深度分析并评审微服务拆分方案",
        attachments=[],
    )
    assert review.route == "team"
    assert review.scenario == "general_research_review"
