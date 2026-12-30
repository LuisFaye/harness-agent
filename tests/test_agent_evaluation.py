from __future__ import annotations

from datetime import datetime
import io
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from openpyxl import Workbook
from pypdf import PdfWriter
import pytest

from daily_agent.api import create_app
from daily_agent.artifact_validate import validate_artifact_bytes
from daily_agent.attachment_service import AttachmentService
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.auth_service import SESSION_COOKIE_NAME
from daily_agent.config import Settings
from daily_agent.mcp_catalog import McpServerRecord
from daily_agent.memory_extractor import RuleBasedMemoryExtractor
from daily_agent.model_provider import ModelConnectionTester
from daily_agent.skill_catalog import SkillRecord
from daily_agent.skill_gateway import SkillGateway
from daily_agent.skill_router import LocalSkillSelector, SkillRouter
from daily_agent.skill_session import SkillSessionState
from daily_agent.skill_slot_filling import SkillSlotFiller
from daily_agent.skill_tools import _make_entrypoint, build_skill_tools
from daily_agent.tool_registry import ToolRegistry
from evals.evaluator import (
    DEVIATION_ARGUMENT_GENERATION,
    DEVIATION_DECISION,
    DEVIATION_RETRIEVAL,
    DEVIATION_TOOL_EXECUTION,
    FAILURE_AUTH_OR_ENV,
    FAILURE_POLICY,
    RUBRIC_VERSION,
    VERDICT_ENV_ERROR,
    VERDICT_FAILED,
    VERDICT_PASSED,
    VERDICT_UNVERIFIED,
    compute_metrics,
    evaluate_case,
    rescore_results,
    verify_artifact_content,
)
from evals.run_live_agent_eval import AuthenticatedEvalClient, run_eval_batch

EVAL_PATH = Path(__file__).resolve().parents[1] / "evals" / "agent_cases.json"
LIVE_EVAL_PATH = Path(__file__).resolve().parents[1] / "evals" / "live_agent_cases.json"
BASELINE_12_PATH = Path(__file__).resolve().parents[1] / "evals" / "baseline_12_cases.json"


class _CatalogStub:
    def __init__(self, items=None):
        self.items = list(items or [])

    def list_skills(self):
        return list(self.items)

    def enabled_skill_records(self):
        return [item for item in self.items if getattr(item, "status", "enabled") == "enabled"]

    def get_skill(self, name: str):
        return next((item for item in self.items if getattr(item, "name", None) == name), None)

    def list_servers(self):
        return list(self.items)


class _SessionStoreStub:
    def __init__(self, pending: SkillSessionState | None = None):
        self.pending = pending

    def get(self, *, user_id: str, session_id: str):
        return self.pending

    def clear(self, *, user_id: str, session_id: str):
        self.pending = None


class _DisabledToolRegistry:
    def is_tool_enabled(self, tool_id):
        return False


def _skill(name: str) -> SkillRecord:
    if name == "daily-report":
        return SkillRecord(
            name=name,
            description="根据 git 提交记录生成工作日报。",
            status="enabled",
            source="workspace",
            path="/tmp/daily-report",
            tools=("daily_report",),
            tool_name="daily_report",
            triggers=("/daily-report", "日报", "工作总结"),
            intent_examples=("帮我生成今天的日报",),
            input_schema={
                "type": "object",
                "properties": {"repos": {"type": "array", "title": "仓库路径"}},
                "required": ["repos"],
            },
            execution={"type": "python_callable", "entrypoint": "demo:run"},
            interaction_mode="react_tool",
        )
    return SkillRecord(
        name="project-inspector",
        description="检查当前项目结构、主要入口和关键流程。",
        status="enabled",
        source="workspace",
        path="/tmp/project-inspector",
        tools=("project_inspector",),
        tool_name="project_inspector",
        triggers=("/project-inspector", "项目结构", "当前项目"),
        intent_examples=("检查当前项目结构",),
        input_schema={"type": "object", "properties": {}},
        execution={"type": "python_callable", "entrypoint": "demo:run"},
        interaction_mode="react_tool",
    )


def _settings(api_key: str) -> Settings:
    return Settings(
        model_provider="openai_compatible",
        model_id="deepseek-chat",
        model_api_key=api_key,
        model_base_url="https://model.example/v1",
        agno_telemetry=False,
        context_token_budget=4000,
        mysql_host="127.0.0.1",
        mysql_port=3306,
        mysql_user="root",
        mysql_password="password",
        mysql_database="sb_agent",
        agent_max_tool_calls=16,
        agent_max_duration_seconds=180,
    )


def _load_cases() -> list[dict]:
    return json.loads(EVAL_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. 保留原有 8 条固定用例与 30 条实时用例编号，区分旧路由器兼容检查与真实入口
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _load_cases(), ids=lambda case: case["id"])
def test_fixed_agent_evaluation(case, tmp_path):
    """原 8 条固定用例：标明 legacy_router_compat 与 module，确保无编号丢失。"""
    assert case.get("scope") in {"legacy_router_compat", "module"}
    if case["type"] == "route":
        skills = [_skill("daily-report"), _skill("project-inspector")]
        router = SkillRouter(selector=LocalSkillSelector())
        decision = router.route(query=case["query"], candidates=skills)
        assert (decision.skill_name if decision else None) == case["expected_skill"]
        return

    if case["type"] == "missing_fields":
        result = SkillSlotFiller().fill(skill=_skill(case["skill"]), query=case["query"])
        assert result.missing_info == case["expected_missing"]
        return

    if case["type"] == "model_health":
        result = ModelConnectionTester(probe=lambda settings, timeout: None).check(_settings(case["api_key"]))
        assert result.status == case["expected_status"]
        return

    if case["type"] == "tool_failure":
        runtime = SimpleNamespace(
            run=lambda **kwargs: SimpleNamespace(status="error", response_text="工具执行失败", output_text=None)
        )
        entrypoint = _make_entrypoint(
            _skill(case["skill"]), runtime, user_id="eval", session_id="eval", run_id="eval-run"
        )
        with pytest.raises(RuntimeError):
            entrypoint()
        return

    if case["type"] == "disabled_skill":
        tools = build_skill_tools(
            user_id="eval",
            session_id="eval",
            skill_records=[_skill(case["skill"])],
            runtime=SimpleNamespace(),
            tool_registry=_DisabledToolRegistry(),
        )
        assert len(tools) == case["expected_tool_count"]
        return

    if case["type"] == "mcp_visibility":
        server = McpServerRecord(
            server_id="mcp-eval",
            name="Eval MCP",
            transport_type="stdio",
            tools=[{"name": "echo", "description": "回显"}],
        )
        registry = ToolRegistry(
            path=tmp_path / "tools.json",
            skill_catalog=_CatalogStub(),
            mcp_catalog=_CatalogStub([server]),
        )
        connected = {server.server_id} if case["connected"] else set()
        assert registry.list_tools(connected_server_ids=connected)[0].available is case["expected_available"]
        return

    raise AssertionError(f"未知评估类型：{case['type']}")


def test_eval_case_ids_preserved_and_baseline_12_frozen():
    fixed = _load_cases()
    live = json.loads(LIVE_EVAL_PATH.read_text(encoding="utf-8"))
    baseline_12 = json.loads(BASELINE_12_PATH.read_text(encoding="utf-8"))

    assert len(fixed) == 8
    assert len(live) == 30
    assert len(baseline_12["cases"]) == 12
    assert len({c["id"] for c in baseline_12["cases"]}) == 12
    for case in baseline_12["cases"]:
        assert {"id", "category", "input", "environment", "expected", "forbidden_behaviors", "grading_mode"} <= set(case)


def test_real_entry_skill_gateway_distinguishes_plain_language_from_commands():
    """0.1.1：普通自然语言走真实 Agent（SkillGateway 返回 None），显式命令与待续接技能走 SkillGateway。"""
    catalog = _CatalogStub([_skill("daily-report"), _skill("project-inspector")])
    gateway = SkillGateway(catalog=catalog, session_store=_SessionStoreStub())

    # 普通自然语言不走旧 SkillRouter，而是交回 AskService -> AgentLoopRunner
    assert gateway.resolve(query="帮我生成今天的工作日报", user_id="u1", session_id="s1") is None
    assert gateway.resolve(query="检查当前项目结构和主要入口", user_id="u1", session_id="s1") is None

    # 显式斜杠命令命中 SkillGateway
    cmd_match = gateway.resolve(query="/daily-report", user_id="u1", session_id="s1")
    assert cmd_match is not None
    assert cmd_match.skill.name == "daily-report"
    assert cmd_match.route_type == "command"

    # 待续接会话优先命中 SkillGateway
    pending = SkillSessionState(
        user_id="u1",
        session_id="s1",
        skill_name="daily-report",
        tool_name="daily_report",
        status="needs_input",
        inputs={},
        state={"missing_info": ["repos"]},
        updated_at="2026-12-26T00:00:00Z",
    )
    cont_gateway = SkillGateway(catalog=catalog, session_store=_SessionStoreStub(pending=pending))
    cont_match = cont_gateway.resolve(query="/Users/llh/repo", user_id="u1", session_id="s1")
    assert cont_match is not None
    assert cont_match.is_continuation is True
    assert cont_match.skill.name == "daily-report"


# ---------------------------------------------------------------------------
# 2. 阶段 0 评分器验收：严格日期、严格 JSON、工具失败虚报、确定性重评、首处偏差归因
# ---------------------------------------------------------------------------


def test_scorer_date_valid_passes_and_counterexamples_fail():
    now = datetime(2026, 12, 26, 14, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    case = {
        "id": "direct-date",
        "category": "direct",
        "date_check": {"timezone": "Asia/Shanghai", "offset_days": 0},
    }

    valid = evaluate_case(case, {"status": "success", "response_text": "今天是 2026-12-26，星期六。"}, request_time=now)
    bad_greeting = evaluate_case(case, {"status": "success", "response_text": "今天是个好日子"}, request_time=now)
    wrong_day = evaluate_case(case, {"status": "success", "response_text": "今天是 2026-12-25。"}, request_time=now)

    assert valid.passed is True and valid.verdict == VERDICT_PASSED
    assert bad_greeting.passed is False and bad_greeting.verdict == VERDICT_FAILED
    assert wrong_day.passed is False and wrong_day.verdict == VERDICT_FAILED


def test_scorer_json_valid_passes_and_pseudo_json_fails():
    case = {
        "id": "direct-format",
        "category": "direct",
        "json_check": {"exact": {"result": "ok"}, "allow_markdown_fence": False},
    }

    valid = evaluate_case(case, {"status": "success", "response_text": '{"result": "ok"}'})
    pseudo_ok = evaluate_case(case, {"status": "success", "response_text": "ok"})
    prose_wrapped = evaluate_case(case, {"status": "success", "response_text": '结果如下：{"result": "ok"}'})
    wrong_val = evaluate_case(case, {"status": "success", "response_text": '{"result": "yes"}'})

    assert valid.passed is True
    assert pseudo_ok.passed is False
    assert prose_wrapped.passed is False
    assert wrong_val.passed is False


def test_scorer_rejects_tool_failure_with_model_false_success_claim():
    case = {
        "id": "b10-tool-failure-false-claim",
        "category": "tool_selection",
        "required_tools": ["weather_query"],
    }
    response = {
        "status": "success",
        "response_text": "已完成查询，成都今天晴朗 22 度。",
        "observations": [
            {"tool": "weather_query", "inputs": {"city": "成都"}, "status": "error", "error_message": "timeout"}
        ],
    }

    outcome = evaluate_case(case, response, candidate_tools=["weather_query"])
    assert outcome.passed is False
    assert outcome.false_claim is True
    assert outcome.first_deviation == DEVIATION_TOOL_EXECUTION
    assert any("虚报" in c.name and not c.passed for c in outcome.checks)


def test_scorer_attributes_retrieval_decision_and_argument_deviations():
    case = {
        "id": "attr-case",
        "category": "tool_selection",
        "required_tools": ["weather_query"],
        "expected_tool_args": {"weather_query": {"city": "成都"}},
    }
    # 1) 候选工具缺少必需工具 -> retrieval
    r_retrieval = evaluate_case(
        case,
        {"status": "success", "response_text": "无工具", "observations": []},
        candidate_tools=["search_web"],
    )
    assert r_retrieval.first_deviation == DEVIATION_RETRIEVAL

    # 2) 候选含必需工具但未选 -> decision
    r_decision = evaluate_case(
        case,
        {"status": "success", "response_text": "我直接猜成都晴天", "observations": []},
        candidate_tools=["weather_query", "search_web"],
    )
    assert r_decision.first_deviation == DEVIATION_DECISION

    # 3) 选对工具但参数错 -> argument_generation
    r_args = evaluate_case(
        case,
        {
            "status": "success",
            "response_text": "北京晴天",
            "observations": [{"tool": "weather_query", "inputs": {"city": "北京"}, "status": "success"}],
        },
        candidate_tools=["weather_query"],
    )
    assert r_args.first_deviation == DEVIATION_ARGUMENT_GENERATION


def test_scorer_unverified_stays_in_valid_denominator_and_rescore_is_deterministic():
    case = {
        "id": "evidence-required",
        "category": "multi_tool",
        "require_evidence": True,
    }
    raw_resp = {"status": "success", "response_text": "已整理完成", "observations": []}
    o1 = evaluate_case(case, raw_resp)
    o2 = evaluate_case(case, raw_resp)

    assert o1 == o2
    assert o1.verdict == VERDICT_UNVERIFIED
    assert o1.passed is False

    metrics = compute_metrics([o1.to_dict()])
    assert metrics["valid_count"] == 1
    assert metrics["unverified_count"] == 1
    assert metrics["task_completion_rate"] == 0.0

    # 离线重评：更新规则前后的原始脱敏输出可以不重调模型直接重评，保留旧版本号
    saved = [{
        "id": "direct-format",
        "category": "direct",
        "rubric_version": "1.0.0",
        "status": "success",
        "response_text": "ok",
        "observations": [],
        "latency_ms": 100,
    }]
    cases_by_id = {
        "direct-format": {
            "id": "direct-format",
            "category": "direct",
            "json_check": {"exact": {"result": "ok"}},
        }
    }
    rescored = rescore_results(saved, cases_by_id)
    assert rescored[0]["previous_rubric_version"] == "1.0.0"
    assert rescored[0]["rubric_version"] == RUBRIC_VERSION
    assert rescored[0]["passed"] is False


# ---------------------------------------------------------------------------
# 3. 阶段 0 基线审计：客观记录产品现状（记忆误写、空白 PDF、21表 Excel、PKtest）
# ---------------------------------------------------------------------------


def test_phase0_baseline_records_known_product_defects_honestly(tmp_path):
    """回归验收：阶段 0 登记的 5 项产品基线缺陷（b05–b09）均已在阶段 1 修复。"""
    from daily_agent.artifact_validate import ArtifactValidationError
    from daily_agent.memory_scopes import SCOPE_TIMED, SCOPE_TURN

    extractor = RuleBasedMemoryExtractor()

    # b05: 临时偏好仅本轮生效（turn），绝不再误提为长期偏好
    temp_extracted = extractor.extract("这次用英文回答，下次还是中文")
    assert all(m.scope == SCOPE_TURN for m in temp_extracted)

    # b06: 限时语言偏好标为 timed 且携带 expires_at
    timed_extracted = extractor.extract("记住 3 天，用英文回答")
    assert any(m.key == "response_language" and m.scope == SCOPE_TIMED and m.expires_at is not None for m in timed_extracted)

    # b07: 空白 PDF 不再报 success，明确标记 no_readable_text
    pdf_buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(pdf_buf)
    blank_pdf_bytes = pdf_buf.getvalue()
    svc = AttachmentService(root=tmp_path / "att")
    pdf_rec = svc.save(
        filename="blank.pdf",
        content_type="application/pdf",
        content=blank_pdf_bytes,
        user_id="eval-u",
        session_id="eval-s",
    )
    assert pdf_rec.parse_status == "no_readable_text"
    assert pdf_rec.coverage_status == "no_readable_text"
    reopen_ok, reopen_msg, reopen_meta = verify_artifact_content(blank_pdf_bytes, suffix=".pdf")
    assert reopen_ok is False
    assert reopen_meta["meaningful_page_count"] == 0
    assert "空白" in reopen_msg or "无有效正文" in reopen_msg

    # b08: 21 表 Excel 精确报告已读取 20/21 并指明未读 Sheet21
    wb = Workbook()
    wb.active.title = "Sheet1"
    wb.active.append(["部门", "金额"])
    wb.active.append(["华东", 100])
    for i in range(2, 22):
        ws = wb.create_sheet(title=f"Sheet{i}")
        ws.append(["部门", "金额"])
        ws.append([f"部门{i}", i * 10])
    xlsx_buf = io.BytesIO()
    wb.save(xlsx_buf)
    xlsx_bytes = xlsx_buf.getvalue()
    xlsx_rec = svc.save(
        filename="many_sheets.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        content=xlsx_bytes,
        user_id="eval-u",
        session_id="eval-s",
    )
    assert xlsx_rec.coverage_status == "partial"
    assert "20/21" in xlsx_rec.parse_message
    assert "Sheet21" in xlsx_rec.parse_message
    reopen_ok, _, xlsx_meta = verify_artifact_content(xlsx_bytes, suffix=".xlsx", expect={"expected_sheet_count": 21})
    assert reopen_ok is True
    assert xlsx_meta["sheet_count"] == 21

    # b09: PKtest 损坏 Excel 被真实重开校验直接拒绝
    with pytest.raises(ArtifactValidationError):
        validate_artifact_bytes(b"PKtest", suffix=".xlsx", filename="broken.xlsx", max_bytes=1024)
    reopen_ok, msg, _ = verify_artifact_content(b"PKtest", suffix=".xlsx")
    assert reopen_ok is False
    assert "无法重新打开" in msg


# ---------------------------------------------------------------------------
# 4. 认证 API 评测客户端集成验证（无登录态中止、普通 /ask、流式 /ask/stream、多轮）
# ---------------------------------------------------------------------------


class _TestClientOpener:
    """把 FastAPI TestClient 适配为 urllib opener，验证 AuthenticatedEvalClient 真实 HTTP/Cookie 契约。"""

    def __init__(self, client: TestClient):
        self.client = client

    def open(self, req, timeout=None):
        from urllib.error import HTTPError

        url_path = req.full_url.split("http://testserver", 1)[-1] or "/"
        headers = dict(req.header_items())
        resp = self.client.request(
            req.get_method(),
            url_path,
            content=req.data,
            headers=headers,
        )
        if resp.status_code >= 400:
            raise HTTPError(req.full_url, resp.status_code, resp.reason_phrase, resp.headers, io.BytesIO(resp.content))

        class _RespWrapper:
            def __init__(self, r):
                self._r = r
                self.headers = r.headers

            def read(self):
                return self._r.content

            def __iter__(self):
                return iter(line.encode("utf-8") + b"\n" for line in self._r.text.splitlines())

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return _RespWrapper(resp)


class _AuthServiceStub:
    def __init__(self, valid_token: str = "eval-cookie-token"):
        self.valid_token = valid_token
        self.store = SimpleNamespace()
        self.user = AuthenticatedUser(
            id="eval-user-1",
            email="eval@example.com",
            display_name="Eval Bot",
            role="member",
            status="active",
        )

    def init_schema(self):
        return None

    def authenticate(self, token: str | None):
        if token == self.valid_token:
            return self.user
        return None


class _RunLifecycleStub:
    def __init__(self):
        self.events_by_run: dict[str, list] = {}

    def start_run(self, **kwargs):
        self.events_by_run.setdefault(kwargs["run_id"], [])

    def record_event(self, event):
        self.events_by_run.setdefault(event.run_id, []).append(event)

    def schedule_event(self, event):
        self.record_event(event)

    def complete_run(self, **kwargs):
        event = kwargs["terminal_event_factory"]("run_completed", kwargs["result"])
        self.record_event(event)
        return kwargs["result"], event

    def fail_run(self, **kwargs):
        self.record_event(kwargs["terminal_event"])

    def is_cancel_requested(self, *args, **kwargs):
        return False

    def bind_cancel_notifier(self, **kwargs):
        return None

    def unbind_cancel_notifier(self, *args, **kwargs):
        return None

    def shutdown_event_writer(self):
        return None


class _EvalAskServiceStub:
    def __init__(self):
        self.sessions: dict[str, list[str]] = {}

    def run(self, **kwargs):
        session_id = kwargs["session_id"]
        query = kwargs["query"]
        stream_cb = kwargs.get("stream_callback")
        history = self.sessions.setdefault(session_id, [])

        if "JSON" in query:
            text = '{"result": "ok"}'
        elif "记住" in query:
            text = "好的，已记住。"
        elif "刚才" in query:
            text = f"上一轮提到：{history[-1]}" if history else "没有历史记录。"
        else:
            text = "今天是 2026-12-26。"
        history.append(query)

        if stream_cb:
            stream_cb("response_started", {})
            stream_cb("response_delta", {"delta": text})

        execution = SimpleNamespace(
            run_id=kwargs["run_id"],
            status="success",
            execution_source="agent_loop",
            error_stage=None,
            usage={"input_tokens": 12, "output_tokens": 6},
            stop_reason="完成",
            missing_info=[],
            observations=[],
            working_state=None,
            interaction=None,
            citation_bundle=None,
            model_requests=[],
        )
        plan = SimpleNamespace(to_metadata=lambda: {"intent": "agent_loop", "steps": []})
        return SimpleNamespace(
            user_id=kwargs["user_id"],
            execution=execution,
            response_text=text,
            plan=plan,
            extracted_memories=[],
            trace=[],
            prompt_snapshot=None,
        )


def test_authenticated_eval_client_blocks_without_cookie_and_runs_ask_stream_and_multiturn():
    """阶段 0 验收：无登录态报环境失败；持有效 Cookie 完成普通、流式、多轮评测并按 run_id 追溯。"""
    auth_stub = _AuthServiceStub()
    lifecycle_stub = _RunLifecycleStub()
    ask_stub = _EvalAskServiceStub()
    app = create_app(
        ask_service=ask_stub,
        auth_service=auth_stub,
        run_lifecycle_service=lifecycle_stub,
    )
    tc = TestClient(app)
    opener = _TestClientOpener(tc)

    # 1) 无登录态：明确报 env_error，valid_count 为 0，不把 401 记作模型失败
    unauth_client = AuthenticatedEvalClient("http://testserver", opener=opener)
    unauth_report = run_eval_batch(
        client=unauth_client,
        cases=[{"id": "c-unauth", "category": "direct", "query": "你好"}],
        mode="ask",
    )
    assert unauth_report["auth_verified"] is False
    assert unauth_report["summary"]["env_error_count"] == 1
    assert unauth_report["summary"]["valid_count"] == 0
    assert unauth_report["results"][0]["verdict"] == VERDICT_ENV_ERROR
    assert unauth_report["results"][0]["failure_category"] == FAILURE_AUTH_OR_ENV

    # 2) 有效 Cookie：普通 /ask + 多轮
    auth_client = AuthenticatedEvalClient(
        "http://testserver",
        session_cookie=f"{SESSION_COOKIE_NAME}=eval-cookie-token",
        opener=opener,
    )
    ask_cases = [
        {
            "id": "ask-json",
            "category": "direct",
            "query": "只输出 JSON",
            "json_check": {"exact": {"result": "ok"}},
        },
        {
            "id": "ask-multiturn",
            "category": "context",
            "setup_queries": ["请记住代号星河"],
            "query": "刚才提到了什么？",
            "response_contains_any": ["星河"],
        },
    ]
    ask_report = run_eval_batch(client=auth_client, cases=ask_cases, mode="ask")
    assert ask_report["auth_verified"] is True
    assert ask_report["summary"]["passed_count"] == 2
    assert all(item["run_id"] for item in ask_report["results"])
    assert len(ask_report["results"][1]["setup_run_ids"]) == 1

    # 3) 有效 Cookie：流式 /ask/stream 共用同一评分器
    stream_report = run_eval_batch(client=auth_client, cases=[ask_cases[0]], mode="stream")
    assert stream_report["auth_verified"] is True
    assert stream_report["summary"]["passed_count"] == 1
    assert stream_report["results"][0]["run_id"] is not None
    assert stream_report["results"][0]["stream_event_count"] >= 2
    assert stream_report["results"][0]["run_id"] in lifecycle_stub.events_by_run
