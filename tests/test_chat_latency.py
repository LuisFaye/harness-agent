"""问答首字延迟优化的回归验证，不调用外部模型或业务数据库。"""
import asyncio
from unittest.mock import MagicMock

import pytest
from agno.exceptions import ModelProviderError
from agno.models.response import ModelResponse

from daily_agent import agent, model_stream
from daily_agent.agent_catalog import building_agent, build_definitions, list_enabled_skill_records
from daily_agent.agent_event_stream import stream_agent_run
from daily_agent.chat_runtime import TurnGovernance
from daily_agent.context import PromptMessageContext
from daily_agent.loop_control import AgentLoopControl, LOCATION_BLOCKED
from daily_agent.loop_outcomes import _query_requires_lookup
from daily_agent.response_route import prefer_direct_answer
from daily_agent.services.agent_service import AskService
from daily_agent.skill_catalog import SkillCatalog
from daily_agent.skill_gateway import SkillGateway
from daily_agent.tool_governance import ToolGovernanceManager
from daily_agent.tool_registry import ToolRegistry


def test_catalog_is_shared_only_during_one_factory_call(monkeypatch):
    scans, lists = [], []
    monkeypatch.setattr(SkillCatalog, "list_skills", lambda self: scans.append(1) or [])
    monkeypatch.setattr(ToolRegistry, "list_tools", lambda self, **kw: lists.append(kw) or [])
    manager = ToolGovernanceManager()
    g = TurnGovernance(manager, None, "u", None)
    g.names = {"run"}
    for _ in range(2):
        with building_agent():
            assert list_enabled_skill_records() == []
            assert build_definitions() == []
            assert g.effective_allowed_tools(user_id="u", project_id=None, task_id=None) == {"run"}
        assert build_definitions() is None
    assert len(scans) == len(lists) == 2
    manager.revoke_user_tool("u", "run")
    assert not g.check_tool_invocation(user_id="u", project_id=None, task_id=None, tool_id="run")[0]
    assert len(lists) == 3 and lists[-1] == {}


def test_non_command_does_not_scan_but_pending_skill_has_priority():
    catalog, sessions = MagicMock(), MagicMock()
    gateway = SkillGateway(catalog=catalog, session_store=sessions)
    sessions.get.return_value = None
    assert gateway.resolve(query="普通问题", user_id="u", session_id="s") is None
    catalog.enabled_skill_records.assert_not_called()
    sessions.get.return_value = MagicMock(skill_name="report")
    catalog.get_skill.return_value = MagicMock(status="enabled", error_message=None, execution=True)
    assert gateway.resolve(query="继续", user_id="u", session_id="s").is_continuation


def test_service_streams_the_actual_prompt_once(monkeypatch, tmp_path):
    from daily_agent.services import agent_service
    from daily_agent import react_runner
    from daily_agent.config import load_settings
    from dataclasses import replace
    from types import SimpleNamespace

    service = AskService(memory_extractor=lambda *a, **kw: [], store_factory=MagicMock())
    service.runtime = (None, None, ToolGovernanceManager(), service.settings)
    service.react_runner.pause_store = MagicMock()
    service.react_runner.pause_store.get_record.return_value = None
    service.skill_gateway.session_store = MagicMock()
    service.skill_gateway.session_store.get.return_value = None
    monkeypatch.setattr(agent_service, "user_workspace_root", lambda uid: tmp_path)
    monkeypatch.setattr(agent_service, "register_run_deliverables_quietly", lambda **kw: None)
    monkeypatch.setattr(agent_service, "schedule_conversation_title", lambda *a: None)
    monkeypatch.setattr(agent_service, "_safe_build_prompt_snapshot", lambda **kw: pytest.fail("重复构建"))
    monkeypatch.setattr(agent.MySQLContextBuilder, "build_prompt_message_context",
                        lambda *a, **kw: PromptMessageContext("", [], "test", 0))
    settings = replace(load_settings(), model_api_key="offline", model_thinking_enabled=True)
    monkeypatch.setattr(agent, "load_settings", lambda: settings)
    built = []

    def run(model_agent, *args, **kwargs):
        built.append(model_agent)
        yield SimpleNamespace(event="RunContent", content='{"blocks":[{"markdown":"说明","source_ids":[]}]}')
        yield SimpleNamespace(event="RunCompleted", content="")

    monkeypatch.setattr(react_runner, "stream_agent_run", run)
    traces = []
    result = service.run("什么是缓存？", trace_callback=traces.append, stream_callback=lambda *a: None)
    assert result.execution.status == "success"
    assert len([event for event in traces if event.key == "prompt_ready"]) == 1
    assert result.prompt_snapshot["instructions"] == built[0].instructions
    assert result.prompt_snapshot["tool_names"] == built[0]._harness_prompt_snapshot.tool_names
    assert built[0].tools and not built[0]._harness_runtime_audit["thinking_enabled"]
    assert settings.model_thinking_enabled
    assert agent.build_agent(query="什么是缓存", has_pending_confirmation=True)._harness_runtime_audit["thinking_enabled"]
    assert agent.build_agent(query="什么是缓存", has_image=True)._harness_runtime_audit["thinking_enabled"]
    assert not agent.build_fast_agent(query="解释缓存").tools


def test_direct_answers_preserve_action_and_lookup_cases():
    assert prefer_direct_answer("请用一句话介绍你自己。")
    assert prefer_direct_answer("什么是缓存？")
    for query in ("可以", "继续", "确认", "上传附件", "帮我分析数据库慢查询", "什么是深度思考？",
                  "查今天成都天气", "你是谁？顺便查询实时股价", "这份文件是什么", "/daily-report"):
        assert not prefer_direct_answer(query)
    assert not _query_requires_lookup("数据库慢查询的常见原因有哪些")
    assert _query_requires_lookup("查询今天线上数据库慢查询的常见原因")
    assert _query_requires_lookup("什么是慢查询？搜索最新资料")
    assert not _query_requires_lookup("你现在有百炼的联网搜索吗")


def test_weather_guard_does_not_block_another_city_or_new_region():
    control = AgentLoopControl()
    def fail(**kwargs):
        raise RuntimeError("天气查询失败：没有找到城市")
    for city in ("乐山市", "四川省乐山市"):
        with pytest.raises(RuntimeError):
            control.tool_hook("weather_query", fail, {"city": city})
    assert LOCATION_BLOCKED in control.tool_hook("weather_query", fail, {"city": "乐山"})
    assert control.tool_call_count == 2
    for city in ("成都", "甘肃省乐山"):
        assert control.tool_hook("weather_query", lambda **kwargs: "有效", {"city": city}) == "有效"


def test_first_output_timeout_retries_once_via_bridge(monkeypatch):
    monkeypatch.setattr(model_stream, "MODEL_FIRST_OUTPUT_SECONDS", 0.02)
    calls = []
    async def stream():
        calls.append(1)
        if len(calls) == 1:
            while True:
                yield ModelResponse(content=" ")
                await asyncio.sleep(0.008)
        await asyncio.sleep(0.04)
        yield ModelResponse(content="OK")

    class FakeAgent:
        def arun(self, *args, **kwargs):
            return model_stream.resilient_model_stream(stream)

    events = list(stream_agent_run(FakeAgent(), "问题"))
    assert len(calls) == 2
    assert events[-2] is model_stream.MODEL_RETRY_EVENT and events[-1].content == "OK"


@pytest.mark.parametrize("part", [dict(content="首字"), dict(reasoning_content="思考"),
                                  dict(tool_calls=[{"id": "tool"}])])
def test_no_retry_after_first_meaningful_output(monkeypatch, part):
    monkeypatch.setattr(model_stream, "MODEL_FIRST_OUTPUT_SECONDS", 0.01)
    calls = []
    async def stream():
        calls.append(1)
        yield ModelResponse(**part)
        await asyncio.sleep(0.03)
        yield ModelResponse(content="后续")
        raise TimeoutError()

    async def consume():
        chunks = []
        with pytest.raises(ModelProviderError):
            async for response in model_stream.resilient_model_stream(stream):
                chunks.append(response)
        assert len(chunks) == 2 and len(calls) == 1

    asyncio.run(consume())
