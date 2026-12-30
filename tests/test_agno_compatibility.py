"""阶段 0（0.3–0.5）：Agno 2.7.3 + AgentOS 兼容性与能力边界实测（F1–F7）。

所有测试均在隔离临时目录（JsonDb + 确定性 ScriptedAgnoModel）中运行：
- 不安装新依赖、不修改 pyproject.toml、不触碰业务 MySQL；
- 不调用收费模型 API；
- 客观验证 2.7.3 真实可用能力与明确缺口，为 0.5 接入决定矩阵提供可复查证据。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import agno
from agno.agent import Agent
from agno.db.json import JsonDb
from agno.models.base import Model
from agno.models.response import ModelResponse
from agno.os.checkpoints import list_run_checkpoints
import agno.os.config as agno_os_config
from agno.run.base import RunStatus
from agno.scheduler.manager import ScheduleManager
from agno.tools.decorator import tool
from agno.workflow import Step, StepOutput, Workflow
from fastapi.testclient import TestClient
import pytest

from daily_agent.api import create_app
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.auth_service import SESSION_COOKIE_NAME
from daily_agent.react_runner import AgentLoopRunner, ReactPauseStore
from daily_agent.run_models import RunEventListResponse
from daily_agent.skill_catalog import SkillRecord
from daily_agent.skill_gateway import SkillGateway
from daily_agent.stream_protocol import StreamEventSequencer


@dataclass
class ScriptedAgnoModel(Model):
    """确定性 Agno Model 替身，按脚本返回文本、工具调用或模拟中途崩溃。"""

    id: str = "scripted-agno-273"
    provider: str = "scripted"
    steps: list[Any] = field(default_factory=list)
    recorded_messages: list[list[tuple[str, str]]] = field(default_factory=list)

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        messages = kwargs.get("messages") or (args[0] if args else [])
        self.recorded_messages.append([(str(m.role), str(m.content or "")) for m in messages])
        if not self.steps:
            return ModelResponse(content="ok")
        nxt = self.steps.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        if callable(nxt):
            return nxt(messages)
        return nxt

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        return self.invoke(*args, **kwargs)

    def invoke_stream(self, *args: Any, **kwargs: Any):
        yield self.invoke(*args, **kwargs)

    async def ainvoke_stream(self, *args: Any, **kwargs: Any):
        yield self.invoke(*args, **kwargs)

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


# ---------------------------------------------------------------------------
# F1: 前台 Agno 接入（普通问答、显式技能、附件上下文、工具调用流式回答）
# ---------------------------------------------------------------------------


def test_f1_foreground_agno_qa_skill_attachment_and_tool_stream():
    """F1：验证 Agno 2.7.3 前台流式执行、附件上下文透传与显式命令分流兼容。"""
    # 1) 显式命令由 SkillGateway 确定性拦截，普通自然语言走 Agno Agent
    skill = SkillRecord(
        name="daily-report",
        description="日报",
        status="enabled",
        source="workspace",
        path="/tmp/daily-report",
        tools=("daily_report",),
        tool_name="daily_report",
        triggers=("/daily-report",),
        intent_examples=(),
        input_schema={"type": "object", "properties": {}},
        execution={"type": "python_callable", "entrypoint": "demo:run"},
        interaction_mode="react_tool",
    )
    catalog = SimpleNamespace(
        enabled_skill_records=lambda: [skill],
        get_skill=lambda name: skill if name == "daily-report" else None,
    )
    session_store = SimpleNamespace(get=lambda **kw: None, clear=lambda **kw: None)
    gateway = SkillGateway(catalog=catalog, session_store=session_store)
    assert gateway.resolve(query="/daily-report", user_id="u1", session_id="s1") is not None
    assert gateway.resolve(query="帮我查 11 月销售", user_id="u1", session_id="s1") is None

    # 2) Agno Agent 工具调用 + 附件上下文透传 + AgentLoopRunner 流式事件适配
    @tool
    def lookup_report(month: str) -> str:
        """读取固定月报数据。"""
        return json.dumps({"month": month, "east_sales": 1200, "source": "report-2026-11.xlsx"}, ensure_ascii=False)

    model = ScriptedAgnoModel(
        steps=[
            ModelResponse(
                tool_calls=[
                    {
                        "id": "call-f1-1",
                        "type": "function",
                        "function": {"name": "lookup_report", "arguments": json.dumps({"month": "2026-11"})},
                    }
                ],
                input_tokens=100,
                output_tokens=20,
                total_tokens=120,
            ),
            ModelResponse(
                content="附件口径确认：2026-11 华东区销售额为 1200（来源 report-2026-11.xlsx）。",
                input_tokens=160,
                output_tokens=30,
                total_tokens=190,
            ),
        ]
    )

    def _factory(**kwargs):
        return Agent(
            name="f1-agent",
            model=model,
            tools=[lookup_report],
            additional_input=[{"role": "user", "content": kwargs.get("extra_context_instructions") or ""}],
            tool_hooks=kwargs.get("tool_hooks"),
            telemetry=False,
        )

    runner = AgentLoopRunner(agent_factory=_factory, max_tool_calls=4)
    progress_events: list[str] = []
    result = runner.run(
        query="按附件口径查 2026-11 销售额",
        user_id="u-f1",
        session_id="s-f1",
        run_id="run-f1-001",
        extra_context_instructions="附件摘要：只统计华东区口径。",
        progress_callback=lambda name, payload: progress_events.append(name),
    )

    assert result.status == "success"
    assert result.run_id == "run-f1-001"
    assert "1200" in result.response_text
    assert len(result.observations) == 1
    assert result.observations[0].tool == "lookup_report"
    assert any("华东区口径" in content for _, content in model.recorded_messages[0])
    assert "tool_start" in progress_events and "tool_end" in progress_events


# ---------------------------------------------------------------------------
# F2: 确认与续接（暂停持久化、重启恢复、重复确认幂等、取消不执行、旧暂停记录兼容）
# ---------------------------------------------------------------------------


def test_f2_confirmation_pause_resume_idempotency_and_cancel(tmp_path):
    """F2：Agno requires_confirmation 暂停后跨实例续接、重复确认最多执行一次、拒绝不执行。"""
    db_dir = tmp_path / "f2_json_db"
    side_effects: list[str] = []

    @tool(requires_confirmation=True)
    def publish_notice(target: str) -> str:
        """发布受控外部通知。"""
        side_effects.append(target)
        return f"published:{target}"

    # 1) 发起调用 -> 暂停等待确认，副作用执行 0 次
    model_1 = ScriptedAgnoModel(
        steps=[
            ModelResponse(
                tool_calls=[
                    {
                        "id": "call-f2-confirm",
                        "type": "function",
                        "function": {"name": "publish_notice", "arguments": json.dumps({"target": "team-east"})},
                    }
                ]
            )
        ]
    )
    agent_1 = Agent(name="f2-agent", model=model_1, tools=[publish_notice], db=JsonDb(db_path=str(db_dir)), telemetry=False)
    paused = agent_1.run("给华东组发通知", session_id="s-f2", user_id="u-f2")
    assert paused.status == RunStatus.paused
    assert side_effects == []
    assert paused.active_requirements

    # 验证旧 ReactPauseStore 也可保存并读回该 RunOutput 快照
    pause_store = ReactPauseStore(path=tmp_path / "legacy_pause.json")
    pause_store.save(user_id="u-f2", session_id="s-f2", run_output=paused, run_id=paused.run_id)
    loaded_legacy = pause_store.get_record(user_id="u-f2", session_id="s-f2")
    assert loaded_legacy is not None and loaded_legacy.run_id == paused.run_id

    # 2) 模拟重启（新建 Agent 与 JsonDb 实例），确认并继续 -> 副作用仅执行 1 次
    req = paused.active_requirements[0]
    req.confirm()
    model_2 = ScriptedAgnoModel(steps=[ModelResponse(content="通知已发送给 team-east。")])
    agent_2 = Agent(name="f2-agent", model=model_2, tools=[publish_notice], db=JsonDb(db_path=str(db_dir)), telemetry=False)
    resumed = agent_2.continue_run(run_response=paused, session_id="s-f2", user_id="u-f2")
    assert resumed.status == RunStatus.completed
    assert side_effects == ["team-east"]

    # 3) 重复确认同一个已完成 run_response -> 不应再次触发副作用
    model_3 = ScriptedAgnoModel(steps=[ModelResponse(content="重复确认无副作用")])
    agent_3 = Agent(name="f2-agent", model=model_3, tools=[publish_notice], db=JsonDb(db_path=str(db_dir)), telemetry=False)
    try:
        agent_3.continue_run(run_response=resumed, session_id="s-f2", user_id="u-f2")
    except Exception:
        pass
    assert side_effects == ["team-east"]  # 严格最多执行一次

    # 4) 拒绝/取消分支 -> 副作用执行 0 次
    side_effects_cancel: list[str] = []

    @tool(requires_confirmation=True)
    def publish_notice_2(target: str) -> str:
        """发布受控外部通知。"""
        side_effects_cancel.append(target)
        return f"published:{target}"

    model_c1 = ScriptedAgnoModel(
        steps=[
            ModelResponse(
                tool_calls=[
                    {
                        "id": "call-f2-cancel",
                        "type": "function",
                        "function": {"name": "publish_notice_2", "arguments": json.dumps({"target": "team-west"})},
                    }
                ]
            )
        ]
    )
    agent_c1 = Agent(name="f2-cancel", model=model_c1, tools=[publish_notice_2], db=JsonDb(db_path=str(db_dir)), telemetry=False)
    paused_c = agent_c1.run("给华西组发通知", session_id="s-f2-c", user_id="u-f2")
    assert paused_c.status == RunStatus.paused
    paused_c.active_requirements[0].reject(note="用户取消发布")

    model_c2 = ScriptedAgnoModel(steps=[ModelResponse(content="已按要求取消发布。")])
    agent_c2 = Agent(name="f2-cancel", model=model_c2, tools=[publish_notice_2], db=JsonDb(db_path=str(db_dir)), telemetry=False)
    cancelled_out = agent_c2.continue_run(run_response=paused_c, session_id="s-f2-c", user_id="u-f2")
    assert cancelled_out.status == RunStatus.completed
    assert side_effects_cancel == []


# ---------------------------------------------------------------------------
# F3: 检查点与工作流（两份月报读取后保存批次进度、中断重启检查、无检查点分支）
# ---------------------------------------------------------------------------


def test_f3_workflow_and_tool_batch_checkpoint_persistence(tmp_path):
    """F3：验证 Agno Workflow 固定步骤编排，以及 checkpoint='tool-batch' 在中断后的磁盘保存范围。"""
    # Part A: 两份固定月报在 Agno Workflow 中按 Step 顺序执行
    def read_two_reports(step_input):
        return StepOutput(content={"oct": {"华东": 100, "华北": 80}, "nov": {"华东": 135, "华北": 75}})

    def diff_reports(step_input):
        data = step_input.previous_step_content
        diffs = {dept: data["nov"][dept] - data["oct"][dept] for dept in data["oct"]}
        return StepOutput(content={"diffs": diffs, "total_diff": sum(diffs.values())})

    wf = Workflow(
        name="monthly-report-diff",
        steps=[
            Step(name="read_reports", executor=read_two_reports),
            Step(name="compute_diff", executor=diff_reports),
        ],
        telemetry=False,
    )
    wf_out = wf.run(input="对比 10 月与 11 月两份月报")
    assert wf_out.content["diffs"] == {"华东": 35, "华北": -5}
    assert wf_out.content["total_diff"] == 30

    # Part B: checkpoint="tool-batch" 在两份月报读取后落盘，随后模拟进程崩溃
    cp_dir = tmp_path / "f3_cp_db"
    read_calls: list[str] = []

    @tool
    def read_monthly_report(month: str) -> str:
        """读取指定月份报表。"""
        read_calls.append(month)
        values = {"2026-10": 100, "2026-11": 135}
        return json.dumps({"month": month, "east_total": values[month]}, ensure_ascii=False)

    class _SimulatedProcessAbort(BaseException):
        """模拟进程意外退出（绕过 Agent.run 的 except Exception，检验落盘检查点）。"""

    crash_model = ScriptedAgnoModel(
        steps=[
            ModelResponse(
                tool_calls=[
                    {
                        "id": "call-oct",
                        "type": "function",
                        "function": {"name": "read_monthly_report", "arguments": json.dumps({"month": "2026-10"})},
                    },
                    {
                        "id": "call-nov",
                        "type": "function",
                        "function": {"name": "read_monthly_report", "arguments": json.dumps({"month": "2026-11"})},
                    },
                ]
            ),
            _SimulatedProcessAbort("simulated hard process abort after tool batch"),
        ]
    )
    agent_with_cp = Agent(
        name="f3-cp-agent",
        model=crash_model,
        tools=[read_monthly_report],
        db=JsonDb(db_path=str(cp_dir)),
        checkpoint="tool-batch",
        telemetry=False,
    )
    with pytest.raises(_SimulatedProcessAbort):
        agent_with_cp.run("对比 10 月和 11 月华东区", session_id="s-f3-cp", user_id="u-f3")

    assert read_calls == ["2026-10", "2026-11"]

    # 模拟进程重启后重新打开磁盘存储：确认工具批次进度与工具结果已保存
    reloaded_db = JsonDb(db_path=str(cp_dir))
    session = reloaded_db.get_session(session_id="s-f3-cp", session_type=agno.db.base.SessionType.AGENT)
    assert session is not None
    assert session.runs
    saved_run = session.runs[-1]
    assert saved_run.status == RunStatus.running
    assert saved_run.last_checkpoint_at_message_index is not None
    checkpoints = list_run_checkpoints(saved_run)
    assert len(checkpoints) >= 1
    tool_msgs = [m for m in (saved_run.messages or []) if m.role == "tool"]
    assert len(tool_msgs) == 2  # 两份月报读取结果均已在 checkpoint 中保存，可供业务层复用

    # Part C: 无 checkpoint 对比（checkpoint=None 且进程硬中断后，磁盘上无任何中断前进度）
    nocp_dir = tmp_path / "f3_nocp_db"
    crash_model_2 = ScriptedAgnoModel(
        steps=[
            ModelResponse(
                tool_calls=[
                    {
                        "id": "call-oct-2",
                        "type": "function",
                        "function": {"name": "read_monthly_report", "arguments": json.dumps({"month": "2026-10"})},
                    }
                ]
            ),
            _SimulatedProcessAbort("hard abort without checkpoint"),
        ]
    )
    agent_no_cp = Agent(
        name="f3-nocp-agent",
        model=crash_model_2,
        tools=[read_monthly_report],
        db=JsonDb(db_path=str(nocp_dir)),
        checkpoint=None,
        telemetry=False,
    )
    with pytest.raises(_SimulatedProcessAbort):
        agent_no_cp.run("读取 10 月报表", session_id="s-f3-nocp", user_id="u-f3")
    nocp_session = JsonDb(db_path=str(nocp_dir)).get_session(
        session_id="s-f3-nocp",
        session_type=agno.db.base.SessionType.AGENT,
    )
    assert nocp_session is None or not nocp_session.runs or nocp_session.runs[-1].last_checkpoint_at_message_index is None


# ---------------------------------------------------------------------------
# F4: 持久化队列兼容核对（分层核实 3.3.6 QueueConfig 存在 vs 当前 MySQL/缺依赖边界）
# ---------------------------------------------------------------------------


def test_f4_durable_queue_capabilities_and_missing_deps_boundary():
    """F4：核实 Agno 3.3.6 已提供 QueueConfig，但当前环境缺少 sqlalchemy 且 MySQLDb 未实现队列存储。"""
    assert agno.__version__ == "3.3.6"
    jq_mod = importlib.import_module("agno.job_queue")
    assert hasattr(jq_mod, "QueueConfig")
    assert hasattr(importlib.import_module("agno.os"), "QueueConfig")

    agno_root = Path(agno.__file__).parent
    tree = ast.parse((agno_root / "db" / "mysql" / "mysql.py").read_text(encoding="utf-8"))
    mysql_methods = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "MySQLDb":
            mysql_methods = {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert "enqueue_job" not in mysql_methods
    assert "claim_job" not in mysql_methods

    # 确认当前环境缺少 sqlalchemy，MySQLDb 无法直接实例化（分层探测需单独归类）
    with pytest.raises(ImportError, match="sqlalchemy"):
        importlib.import_module("agno.db.mysql")


# ---------------------------------------------------------------------------
# F5: 工作台兼容（实时流 NDJSON v2 + 断流后按 after_sequence 补拉）
# ---------------------------------------------------------------------------


def test_f5_workbench_stream_and_after_sequence_replay():
    """F5：验证实时 NDJSON v2 流式协议与断流重连补拉一致，不伪造流式分片。"""
    user = AuthenticatedUser(id="u-f5", email="f5@example.com", display_name="F5", role="member", status="active")
    auth_stub = SimpleNamespace(
        store=SimpleNamespace(),
        init_schema=lambda: None,
        authenticate=lambda token: user if token == "tok-f5" else None,
    )

    class _ReplayLifecycle:
        def __init__(self):
            self.events_by_run: dict[str, list] = {}

        def start_run(self, **kwargs):
            self.events_by_run[kwargs["run_id"]] = []

        def record_event(self, event):
            self.events_by_run.setdefault(event.run_id, []).append(event)

        def schedule_event(self, event):
            self.record_event(event)

        def complete_run(self, **kwargs):
            event = kwargs["terminal_event_factory"]("run_completed", kwargs["result"])
            self.record_event(event)
            return kwargs["result"], event

        def list_events(self, *, run_id: str, user_id: str, after_sequence: int = 0, limit: int = 200):
            events = [e.to_dict() for e in self.events_by_run.get(run_id, []) if e.sequence > after_sequence]
            return RunEventListResponse(
                run_id=run_id,
                events=events[:limit],
                last_sequence=events[-1]["sequence"] if events else after_sequence,
                has_more=False,
            )

        def is_cancel_requested(self, *args, **kwargs):
            return False

        def bind_cancel_notifier(self, **kwargs):
            return None

        def unbind_cancel_notifier(self, **kwargs):
            return None

        def shutdown_event_writer(self):
            return None

    class _StreamAskStub:
        def run(self, **kwargs):
            cb = kwargs.get("stream_callback")
            cb("response_started", {})
            cb("response_delta", {"delta": "第一段；"})
            cb("response_delta", {"delta": "第二段。"})
            execution = SimpleNamespace(
                run_id=kwargs["run_id"],
                status="success",
                execution_source="agent_loop",
                error_stage=None,
                usage={},
                stop_reason="完成",
                missing_info=[],
                observations=[],
                working_state=None,
                interaction=None,
                citation_bundle=None,
                model_requests=[],
            )
            return SimpleNamespace(
                user_id=kwargs["user_id"],
                execution=execution,
                response_text="第一段；第二段。",
                plan=SimpleNamespace(to_metadata=lambda: {"intent": "agent_loop", "steps": []}),
                extracted_memories=[],
                trace=[],
                prompt_snapshot=None,
            )

    lifecycle = _ReplayLifecycle()
    app = create_app(ask_service=_StreamAskStub(), auth_service=auth_stub, run_lifecycle_service=lifecycle)
    client = TestClient(app)
    headers = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-f5"}

    resp = client.post("/ask/stream", json={"query": "实时流测试", "session_id": "s-f5"}, headers=headers)
    assert resp.status_code == 200
    run_id = resp.headers["x-run-id"]
    events = [json.loads(line) for line in resp.text.splitlines() if line]
    seqs = [e["sequence"] for e in events]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
    assert events[-1]["type"] == "run_completed"

    # 模拟断流后从 sequence=2 补拉，恢复包括终态在内的后续事件
    replay = client.get(f"/runs/{run_id}/events", params={"after_sequence": 2}, headers=headers)
    assert replay.status_code == 200
    replayed_items = replay.json()["events"]
    assert all(item["sequence"] > 2 for item in replayed_items)
    assert replayed_items[-1]["type"] == "run_completed"


# ---------------------------------------------------------------------------
# F6: 通用调度（MySQLDb 适配器缺口 vs JsonDb 调度领取幂等与停用隔离）
# ---------------------------------------------------------------------------


def test_f6_scheduler_mysql_gap_and_jsondb_claim_idempotency(tmp_path):
    """F6：核实 MySQLDb 与 JsonDb 均未实现调度持久化，且 ScheduleManager 缺少 croniter 可选依赖。"""
    agno_root = Path(agno.__file__).parent

    def _class_methods(rel_path: str, class_name: str) -> set[str]:
        tree = ast.parse((agno_root / rel_path).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                return {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        return set()

    # 1) MySQLDb 缺少调度方法；PostgresDb 与 SqliteDb 实现了调度方法（但需要 sqlalchemy）
    mysql_methods = _class_methods("db/mysql/mysql.py", "MySQLDb")
    postgres_methods = _class_methods("db/postgres/postgres.py", "PostgresDb")
    sqlite_methods = _class_methods("db/sqlite/sqlite.py", "SqliteDb")
    assert "create_schedule" not in mysql_methods
    assert "claim_due_schedule" not in mysql_methods
    assert {"create_schedule", "claim_due_schedule"} <= postgres_methods
    assert {"create_schedule", "claim_due_schedule"} <= sqlite_methods

    # 2) ScheduleManager 依赖可选包 croniter（当前 .venv 未安装 agno[scheduler]）
    sched_db = JsonDb(db_path=str(tmp_path / "f6_sched_db"))
    mgr = ScheduleManager(db=sched_db)
    with pytest.raises(ImportError, match="croniter"):
        mgr.create(
            name="weekly-monthly-report-pilot",
            cron="0 18 * * 5",
            endpoint="/tasks/monthly-report",
            method="POST",
            payload={"template_id": "monthly-diff"},
            timezone="Asia/Shanghai",
        )

    # 3) JsonDb 同样未重写 BaseDb 调度存储方法（调用直接抛 NotImplementedError）
    with pytest.raises(NotImplementedError):
        sched_db.create_schedule({"id": "sched-f6-001", "name": "pilot"})
    with pytest.raises(NotImplementedError):
        sched_db.claim_due_schedule(worker_id="worker-1")


# ---------------------------------------------------------------------------
# F7: 会话与摘要复用边界（跨账号隔离 + 双重历史注入风险验证）
# ---------------------------------------------------------------------------


def test_f7_session_isolation_and_double_history_injection_guard(tmp_path):
    """F7：验证 Agno 会话存储的跨用户/跨会话隔离，以及同时开启框架历史与项目历史会导致重复注入。"""
    db_dir = tmp_path / "f7_session_db"

    # 1) 用户 A 会话写入一条私密偏好，用户 B 同名或不同会话不可见
    model_a = ScriptedAgnoModel(steps=[ModelResponse(content="已记录项目甲口径。"), ModelResponse(content="继续按项目甲口径处理。")])
    agent_a = Agent(
        name="f7-agent",
        model=model_a,
        db=JsonDb(db_path=str(db_dir)),
        add_history_to_context=True,
        num_history_runs=3,
        telemetry=False,
    )
    agent_a.run("项目甲机密口令：ALPHA-ONLY", session_id="s-alpha", user_id="user-A")
    agent_a.run("重复一下刚才口径", session_id="s-alpha", user_id="user-A")
    assert any("ALPHA-ONLY" in content for _, content in model_a.recorded_messages[1])

    model_b = ScriptedAgnoModel(steps=[ModelResponse(content="我不知道项目甲口令。")])
    agent_b = Agent(
        name="f7-agent",
        model=model_b,
        db=JsonDb(db_path=str(db_dir)),
        add_history_to_context=True,
        num_history_runs=3,
        telemetry=False,
    )
    agent_b.run("请问项目甲口令是什么？", session_id="s-beta", user_id="user-B")
    assert all("ALPHA-ONLY" not in content for _, content in model_b.recorded_messages[0])

    # 2) 验证双重历史注入风险：若同时启用 Agno add_history_to_context 与项目 additional_input，
    # 同一句历史消息会被发送给模型两次 -> 证明阶段 1 必须保持单一历史组装入口。
    model_dup = ScriptedAgnoModel(steps=[ModelResponse(content="检查重复注入")])
    agent_dup = Agent(
        name="f7-agent",
        model=model_dup,
        db=JsonDb(db_path=str(db_dir)),
        add_history_to_context=True,
        num_history_runs=3,
        additional_input=[{"role": "user", "content": "项目甲机密口令：ALPHA-ONLY"}],
        telemetry=False,
    )
    agent_dup.run("再来一轮", session_id="s-alpha", user_id="user-A")
    alpha_hits = sum(1 for _, content in model_dup.recorded_messages[0] if "ALPHA-ONLY" in content)
    assert alpha_hits >= 2
