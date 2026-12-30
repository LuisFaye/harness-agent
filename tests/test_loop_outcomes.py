"""漏调工具与能力询问的终态判定。"""

from daily_agent.executor import SUCCESS, ExecutionResult
from daily_agent.loop_outcomes import (
    _query_requires_lookup,
    should_accept_unavailable_tool_explanation,
    should_report_missing_tool_call,
)
from daily_agent.planner import TaskPlan


def _success(response_text: str) -> ExecutionResult:
    return ExecutionResult(
        status=SUCCESS,
        response_text=response_text,
        plan=TaskPlan(intent="agent_loop", steps=[], missing_info=[], risk_level="low"),
        observations=[],
        stop_reason="任务完成",
        missing_info=[],
    )


def test_capability_questions_are_not_treated_as_lookup():
    assert not _query_requires_lookup("你现在有百炼的联网搜索吗")
    assert not _query_requires_lookup("你有没有联网搜索")
    assert not _query_requires_lookup("当前是否支持联网搜索？")
    assert not _query_requires_lookup("你能不能联网搜索")
    assert _query_requires_lookup("帮我搜索 OpenAI 官网")
    assert _query_requires_lookup("联网搜索今天的三条 AI 新闻")
    assert _query_requires_lookup("什么是慢查询？搜索最新资料")


def test_capability_question_does_not_require_tool_call():
    result = _success("没有。我这轮启用的能力里没有接入阿里云百炼的联网搜索接口。")
    assert not should_report_missing_tool_call("你现在有百炼的联网搜索吗", result)


def test_lookup_without_tools_still_requires_retry():
    result = _success("我来帮你查询美光科技的股票价格。")
    assert should_report_missing_tool_call("帮我查询美光科技股票票多少", result)


def test_unavailable_tool_explanation_is_accepted_after_retry():
    result = _success("当前没有接入联网搜索工具，所以没法按关键词检索公开网页。")
    assert should_accept_unavailable_tool_explanation(result)
    pretending = _success("我来帮你查询今天的新闻。")
    assert not should_accept_unavailable_tool_explanation(pretending)
