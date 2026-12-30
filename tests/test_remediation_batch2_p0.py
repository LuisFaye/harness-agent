"""第二批 P0 审查整改（R09–R11）全链路验收测试：对话接月报 Workflow、S1/S6 实跑、自动化真实执行与心跳。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
import pytest

from daily_agent.api import create_app
from daily_agent.artifact_service import ArtifactService
from daily_agent.attachment_service import AttachmentService
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.auth_service import SESSION_COOKIE_NAME
from daily_agent.automation_models import (
    AutomationTemplate,
    NOTIFY_CHANGE_ONLY,
    PLAN_STATUS_ENABLED,
    ScheduleRule,
    TRIGGER_EVENT,
)
from daily_agent.automation_store import AutomationStore
from daily_agent.loop_control import (
    AgentLoopControl,
    NEEDS_VERIFICATION_BLOCKED,
    PERMISSION_DENIED_BLOCKED,
    REPEATED_CALL_BLOCKED,
    TOOL_LIMIT_BLOCKED,
)
from daily_agent.project_space import ProjectSpaceStore
from daily_agent.executor import ExecutionResult
from daily_agent.planner import TaskPlan
from daily_agent.services.agent_models import AskServiceResult
from daily_agent.task_models import TASK_STATUS_COMPLETED, TASK_STATUS_FAILED, TaskBudget
from daily_agent.task_store import TaskStore
from daily_agent.workflows.monthly_report_workflow import MonthlyReportInput, MonthlyReportWorkflowRunner


def _make_auth(users: dict[str, AuthenticatedUser]):
    return SimpleNamespace(store=SimpleNamespace(), init_schema=lambda: None, authenticate=lambda tok: users.get(tok))


def _xlsx_bytes(rows: list[list], headers: list[str] | None = None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "月报"
    ws.append(headers or ["部门", "大区", "金额", "单位"])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


class _CountingLifecycleService:
    """记录 start_run / persist_user_message 与事件流，用于验证去重与唯一终态。"""

    def __init__(self) -> None:
        self.user_messages_persisted = 0
        self.events: dict[str, list[dict]] = {}
        self.results: dict[str, dict] = {}

    def start_run(self, *, run_id: str, user_id: str, session_id: str, query_text: str, persist_user_message: bool = True, **kwargs):
        if persist_user_message:
            self.user_messages_persisted += 1
        self.events.setdefault(run_id, [])

    def record_event(self, event) -> None:
        self.events.setdefault(event.run_id, []).append({"seq": event.sequence, "type": event.type, "payload": event.payload})

    def schedule_event(self, event) -> None:
        self.record_event(event)

    def bind_cancel_notifier(self, **kwargs) -> None:
        pass

    def is_cancel_requested(self, run_id: str, *, user_id: str) -> bool:
        return False

    def complete_run(self, *, run_id: str, user_id: str, result: dict, terminal_event_factory):
        self.results[run_id] = result
        ev_type = "run_completed" if result.get("status") != "error" else "run_failed"
        ev = terminal_event_factory(ev_type, result)
        self.record_event(ev)
        return result, ev

    def fail_run(self, **kwargs) -> None:
        pass

    def shutdown_event_writer(self) -> None:
        pass


def test_r09_sync_and_stream_chat_dispatch_dedupe_amend_and_greeting_guard(tmp_path: Path):
    """R09：同一组附件分别走 /ask 和 /ask/stream 产出真实任务与 Excel；重复提交仅 1 消息 1 任务；问候不建任务；修订口径 + 排队独立问题。"""
    users = {
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
    }
    task_store = TaskStore(root=tmp_path / "tasks")
    att_svc = AttachmentService(root=tmp_path / "attachments")
    art_svc = ArtifactService(root=tmp_path / "artifacts", workspace_root=tmp_path / "ws")
    (tmp_path / "ws").mkdir()
    lifecycle = _CountingLifecycleService()
    ask_stub = SimpleNamespace(
        run=lambda **kw: AskServiceResult(
            query=kw["query"],
            user_id=kw["user_id"],
            session_id=kw["session_id"],
            plan=TaskPlan(intent=kw["query"], steps=[], missing_info=[], risk_level="low"),
            execution=ExecutionResult(
                status="success",
                response_text="你好，请问有什么可以帮您？",
                plan=TaskPlan(intent=kw["query"], steps=[], missing_info=[], risk_level="low"),
                observations=[],
                stop_reason="本地处理简单请求",
                missing_info=[],
                run_id=kw.get("run_id") or "run-hi",
                execution_source="local_shortcut",
            ),
            extracted_memories=[],
            trace=[],
            prompt_snapshot=None,
        )
    )
    app = create_app(
        auth_service=_make_auth(users),
        ask_service=ask_stub,
        task_store=task_store,
        attachment_service=att_svc,
        artifact_service=art_svc,
        automation_store=AutomationStore(root=tmp_path / "auto"),
        project_store=ProjectSpaceStore(root=tmp_path / "proj"),
        run_lifecycle_service=lifecycle,
    )
    client = TestClient(app)
    h1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}

    # 7.2 验收数据（含华南 D3 干扰行）
    rows_a = [["D0", "华东", 10, "元"], ["D1", "华东", 10, "元"], ["D2", "华东", 10, "元"], ["D3", "华南", 10, "元"]]
    rows_b_v1 = [["D0", "华东", 20, "元"], ["D1", "华东", 20, "元"], ["D2", "华东", 20, "元"], ["D3", "华南", 60, "元"]]
    rows_b_v2 = [["D0", "华东", 110, "元"], ["D1", "华东", 110, "元"], ["D2", "华东", 110, "元"], ["D3", "华南", 60, "元"]]

    # 1) 缺附件询问 -> needs_input，不建无限排队任务
    r_missing = client.post("/ask", headers=h1, json={"session_id": "s-miss", "query": "比较两期月报差额并生成 Excel"})
    assert r_missing.status_code == 200 and r_missing.json()["status"] == "needs_input"
    assert r_missing.json()["task_id"] is None

    # 2) 会话 s-sync 上传两期附件，走同步 /ask + 相同 client_request_id 重发
    up_a = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-sync"},
        files={"file": ("A期.xlsx", _xlsx_bytes(rows_a), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()
    up_b = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-sync"},
        files={"file": ("B期初版.xlsx", _xlsx_bytes(rows_b_v1), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()

    before_msgs = lifecycle.user_messages_persisted
    req_body = {
        "session_id": "s-sync",
        "query": "比较两期各部门差额，按 B 减 A，生成带合计的 Excel，并说明变化",
        "attachment_ids": [up_a["id"], up_b["id"]],
        "client_request_id": "req-r09-sync-1",
    }
    res1 = client.post("/ask", headers=h1, json=req_body)
    res2 = client.post("/ask", headers=h1, json=req_body)
    assert res1.status_code == 200 and res2.status_code == 200
    d1, d2 = res1.json(), res2.json()
    assert d1["status"] == "success" and d1["task_id"] == d2["task_id"]
    assert d2["deduped"] is True
    assert lifecycle.user_messages_persisted - before_msgs == 1  # 重复提交仅 1 条用户消息
    assert "+80.00" in d1["response_text"]  # 初版全部地区差额 80 元
    assert len(d1["artifact_ids"]) == 1

    # 3) 会话 s-stream 上传同一组附件，走流式 /ask/stream，验证 NDJSON 协议和唯一终态
    up_a2 = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-stream"},
        files={"file": ("A期.xlsx", _xlsx_bytes(rows_a), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()
    up_b2 = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-stream"},
        files={"file": ("B期初版.xlsx", _xlsx_bytes(rows_b_v1), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()
    stream_resp = client.post(
        "/ask/stream",
        headers=h1,
        json={
            "session_id": "s-stream",
            "query": "比较两期月报差额，生成带合计的 Excel",
            "attachment_ids": [up_a2["id"], up_b2["id"]],
            "client_request_id": "req-r09-stream-1",
        },
    )
    assert stream_resp.status_code == 200
    events = [json.loads(line) for line in stream_resp.text.splitlines() if line.strip()]
    types = [e["type"] for e in events]
    assert types[0] == "run_started"
    assert "response_completed" in types
    assert types.count("run_completed") == 1
    completed_ev = next(e for e in events if e["type"] == "run_completed")
    stream_task_id = completed_ev["payload"]["result"]["task_id"]
    assert stream_task_id and stream_task_id != d1["task_id"]
    assert "+80.00" in completed_ev["payload"]["result"]["response_text"]

    # 4) 修订口径“只算华东” + 排队独立问题 + 换版 B 期修订版 -> 经 /tasks/{id}/execute 得到 300 元（不含 D3）
    up_b_v2 = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-sync"},
        files={"file": ("B期修订版.xlsx", _xlsx_bytes(rows_b_v2), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()
    # 先新建一条任务并暂停后修订，再换版继续（完整 7.2 流程）
    t_flow = task_store.get_task(d1["task_id"], user_id="u1")
    # 另建任务模拟暂停 -> 修订“只算华东” -> 排队无关问题 -> 换 B 期修订版继续
    t_new_resp = client.post(
        "/tasks",
        headers=h1,
        json={
            "session_id": "s-sync",
            "original_goal": "比较两期月报差额并生成带合计的 Excel",
            "steps": [
                {"step_id": "read_reports", "title": "读取两份月报", "depends_on": []},
                {"step_id": "align_depts", "title": "对齐部门", "depends_on": ["read_reports"]},
                {"step_id": "compute_diff", "title": "计算差额", "depends_on": ["align_depts"]},
                {"step_id": "emit_deliverable", "title": "生成交付", "depends_on": ["compute_diff"]},
            ],
        },
    )
    t_new_id = t_new_resp.json()["task"]["task_id"]
    # 修订“只算华东” + 排队无关问题
    assert client.post(
        f"/tasks/{t_new_id}/instructions",
        headers=h1,
        json={"client_request_id": "amend-east-1", "kind": "amend", "content": "只算华东", "invalidated_step_ids": ["compute_diff"]},
    ).status_code == 200
    assert client.post(
        f"/tasks/{t_new_id}/instructions",
        headers=h1,
        json={"client_request_id": "queue-other-1", "kind": "queue", "content": "顺便讲一下什么是缓存穿透"},
    ).status_code == 200
    exec_v2 = client.post(
        f"/tasks/{t_new_id}/execute",
        headers=h1,
        json={"attachment_ids": [up_a["id"], up_b_v2["id"]]},
    )
    assert exec_v2.status_code == 200
    exec_data = exec_v2.json()
    assert exec_data["status"] == "success"
    assert "+300.00" in exec_data["response_text"]
    assert len(exec_data["queued_followups"]) == 1
    assert "缓存穿透" not in " ".join(exec_data["task"]["active_requirements"])
    # 下载并重开最终 Excel 验证 D0-D2 各 100、不含 D3
    art_id = exec_data["artifact_ids"][0]
    raw_xlsx, _ = art_svc.download_content(art_id, user_id="u1", session_id="s-sync")
    wb = load_workbook(io.BytesIO(raw_xlsx), data_only=False)
    sheet = wb["差额汇总"]
    depts = [sheet.cell(r, 1).value for r in range(2, sheet.max_row)]
    assert depts == ["D0", "D1", "D2"]
    wb.close()

    # 5) 问候不建任务
    before_tasks = len(task_store.list_all_tasks(user_id="u1"))
    r_hi = client.post("/ask", headers=h1, json={"session_id": "s-hi", "query": "你好"})
    assert r_hi.status_code == 200
    assert len(task_store.list_all_tasks(user_id="u1")) == before_tasks


def test_r10_s1_loop_control_and_s6_workflow_verify_repair_real_execution(tmp_path: Path):
    """R10：S1 真实接入 AgentLoopControl（超时重试、同参空转、写后丢回执、撤权、预算）；S6 真实约束月报交付并局部修复。"""
    # Part A: AgentLoopControl + S1 统一执行边界
    read_calls = {"n": 0}
    write_calls = {"n": 0}
    authorized_flag = {"ok": True}
    receipt_state = {"status": None, "verified": None}

    def flaky_read(query: str):
        read_calls["n"] += 1
        if read_calls["n"] == 1:
            raise TimeoutError("upstream read timeout")
        return f"read-ok:{query}"

    def external_write(target: str):
        write_calls["n"] += 1
        return f"written:{target}"

    ctrl = AgentLoopControl(
        max_tool_calls=5,
        max_transient_retries=1,
        write_tools={"publish_report"},
        authorization_check=lambda tool, args: (authorized_flag["ok"], "权限已撤销"),
        receipt_checker=lambda tool, args: (
            (receipt_state["status"], lambda: receipt_state["verified"]) if tool == "publish_report" else (None, None)
        ),
    )

    # 1) 读超时有限重试成功（工具侧调用 2 次，均计入同一预算）
    out1 = ctrl.tool_hook("read_sheet", flaky_read, {"query": "q1"})
    assert out1 == "read-ok:q1" and read_calls["n"] == 2
    assert ctrl.s1_metrics["valid_retries"] == 1

    # 2) 同参空转拦截（不再执行）
    out_rep = ctrl.tool_hook("read_sheet", flaky_read, {"query": "q1"})
    assert REPEATED_CALL_BLOCKED in out_rep and read_calls["n"] == 2

    # 3) 写后丢回执（无法核实 -> needs_verification，不重复写）
    receipt_state["status"] = "prepared"
    receipt_state["verified"] = None
    out_unv = ctrl.tool_hook("publish_report", external_write, {"target": "mail"})
    assert NEEDS_VERIFICATION_BLOCKED in out_unv and write_calls["n"] == 0

    # 4) 权限撤销 -> 立即拦截，调用 0 次
    authorized_flag["ok"] = False
    out_deny = ctrl.tool_hook("read_sheet", flaky_read, {"query": "q2"})
    assert PERMISSION_DENIED_BLOCKED in out_deny and read_calls["n"] == 2

    # Part B: S6 在月报工作流真实交付前复核 + 局部修复（漏读 21 表、少一列、缺结论、合计错误、损坏文件、无进展停机）
    ws = tmp_path / "ws"
    ws.mkdir()
    store = TaskStore(root=tmp_path / "tasks")
    art = ArtifactService(root=tmp_path / "artifacts", workspace_root=ws)
    runner = MonthlyReportWorkflowRunner(task_store=store, artifact_service=art, workspace_root=ws)
    p_a = tmp_path / "a.xlsx"
    p_b = tmp_path / "b.xlsx"
    p_a.write_bytes(_xlsx_bytes([["D0", "华东", 10, "元"], ["D1", "华东", 10, "元"]]))
    p_b.write_bytes(_xlsx_bytes([["D0", "华东", 30, "元"], ["D1", "华东", 50, "元"]]))
    # 在真实第 21 表放入独有金额，确保补读包含真实文件 I/O 和重新计算。
    book = load_workbook(p_b)
    for i in range(2, 22):
        sheet = book.create_sheet(f"Sheet{i}")
        sheet.append(["部门", "大区", "金额", "单位"])
        sheet.append(["D0", "华东", 100 if i == 21 else 1, "元"])
    book.save(p_b)
    book.close()
    inp = MonthlyReportInput(period_a_label="A", period_b_label="B", period_a_path=p_a, period_b_path=p_b)

    # 逐项注入 5 类可修复缺陷，验证保留失败初稿证据、局部修复步骤、最终复验通过
    cases = [
        ("missing_col", {"inject_missing_column": True}, "rebuild_excel"),
        ("missing_sheet21", {"inject_unread_sheets": ["Sheet21"]}, "read_missing_sheets"),
        ("wrong_total", {"inject_wrong_total": True}, "recompute_total"),
        ("missing_conclusion", {"inject_missing_conclusion_first_draft": True}, "regenerate_conclusions"),
        ("unreadable_file", {"inject_unreadable_excel": True}, "rebuild_excel"),
    ]
    for name, flags, expected_step in cases:
        t, _ = runner.create_task(user_id="u1", session_id=f"s-{name}", goal=f"月报测试-{name}")
        res = runner.run_task(task_id=t.task_id, user_id="u1", inputs=inp, **flags)
        assert res.status == TASK_STATUS_COMPLETED, f"{name} 应经 S6 修复后完成"
        assert res.s6_report is not None and res.s6_report["repair_attempts"] == 1
        assert expected_step in res.s6_report["executed_repair_steps"]
        assert len(res.s6_report["versions"]) == 2  # 保留首次失败版本与修复后复验版本
        assert len(res.draft_artifact_ids) == 1
        assert res.verification_passed is True
        assert res.total_diff == 179.0

    # 持续无进展缺陷 -> 不超过上限提前停止，不得标为 completed
    t_stuck, _ = runner.create_task(user_id="u1", session_id="s-stuck", goal="持续缺陷停机测试")
    res_stuck = runner.run_task(
        task_id=t_stuck.task_id,
        user_id="u1",
        inputs=inp,
        inject_missing_column=True,
        inject_persistent_defect=True,
        max_s6_repairs=2,
    )
    assert res_stuck.status == TASK_STATUS_FAILED
    assert res_stuck.s6_report is not None and res_stuck.s6_report["repair_attempts"] <= 2
    assert "无新进展" in res_stuck.s6_report["stopped_reason"]


def test_r11_real_manual_automation_upload_event_and_heartbeat_staleness(tmp_path: Path):
    """R11：真实月报自动化手动执行、上传完成自动事件去重触发、损坏上传不触发、心跳过期告警。"""
    users = {
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
    }
    auto_store = AutomationStore(root=tmp_path / "auto")
    task_store = TaskStore(root=tmp_path / "tasks")
    att_svc = AttachmentService(root=tmp_path / "att")
    art_svc = ArtifactService(root=tmp_path / "art", workspace_root=tmp_path / "ws")
    (tmp_path / "ws").mkdir()
    app = create_app(
        auth_service=_make_auth(users),
        task_store=task_store,
        automation_store=auto_store,
        attachment_service=att_svc,
        artifact_service=art_svc,
        project_store=ProjectSpaceStore(root=tmp_path / "proj"),
    )
    client = TestClient(app)
    h1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}

    # 1) 上传两份真实月报附件
    a_up = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-auto"},
        files={"file": ("A.xlsx", _xlsx_bytes([["D0", "华东", 10, "元"]]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()
    b_up = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-auto"},
        files={"file": ("B.xlsx", _xlsx_bytes([["D0", "华东", 50, "元"]]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()

    # 2) 创建绑定真实输入附件的通用自动化计划，手动执行产出真实可下载 Excel，且相同内容第二次按 change_only 静默
    plan_resp = client.post(
        "/automations",
        headers=h1,
        json={
            "name": "真实月报周期对比",
            "goal": "对比两期月报生成 Excel",
            "input_sources": [a_up["id"], b_up["id"]],
            "expects_artifact": True,
            "rule": {"kind": "daily", "timezone": "Asia/Shanghai", "hour": 9, "minute": 0},
            "enabled": True,
            "notify_policy": NOTIFY_CHANGE_ONLY,
        },
    ).json()
    plan_id = plan_resp["plan_id"]
    run1 = client.post(f"/automations/{plan_id}/run-now", headers=h1).json()
    assert run1["status"] == "completed" and run1["notified"] is True and run1["artifact_id"]
    # 验证通知里的产物可真实打开
    notif_open = client.get(f"/automations/notifications/{run1['notification_id']}/artifact?which=current", headers=h1)
    assert notif_open.status_code == 200 and notif_open.json()["authorized"] is True
    # 再次相同输入执行 -> 按 change_only 静默
    run2 = client.post(f"/automations/{plan_id}/run-now", headers=h1).json()
    assert run2["status"] == "completed" and run2["changed"] is False and run2["notified"] is False

    # 3) 创建 file_uploaded 事件触发计划；正常上传触发 1 次，损坏 Excel（parse_status=error）不触发
    ev_plan = client.post(
        "/automations",
        headers=h1,
        json={
            "name": "上传完成触发月报",
            "goal": "上传后对比月报",
            "input_sources": [a_up["id"], b_up["id"]],
            "rule": {"kind": TRIGGER_EVENT, "event_type": "file_uploaded"},
            "enabled": True,
        },
    ).json()
    client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-auto"},
        files={"file": ("good_trigger.xlsx", _xlsx_bytes([["D0", "华东", 99, "元"]]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    after_good = auto_store.get_plan(ev_plan["plan_id"], user_id="u1")
    assert len(after_good.deliveries) == 1 and after_good.deliveries[0].status == "completed"

    # 损坏的 xlsx 上传（parse_status == "error"）绝不触发自动化
    client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-auto"},
        files={"file": ("broken.xlsx", b"not-a-zip-excel", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    after_broken = auto_store.get_plan(ev_plan["plan_id"], user_id="u1")
    assert len(after_broken.deliveries) == 1

    # 4) 心跳检测：未运行调度进程时为 unknown，记录心跳后为 active，超时后变为 stale
    h_init = client.get("/automations/health", headers=h1).json()
    assert h_init["worker_heartbeat"] == "unknown" and h_init["scheduled_execution_enabled"] is False
    now = datetime.now(timezone.utc)
    auto_store.record_scheduler_heartbeat(worker_id="sched-1", scanned_count=1, now_utc=now)
    assert client.get("/automations/health", headers=h1).json()["worker_heartbeat"] == "active"
    # 模拟调度进程停止超过 5 分钟 -> stale
    auto_store.record_scheduler_heartbeat(worker_id="sched-1", scanned_count=1, now_utc=now - timedelta(minutes=5))
    h_stale = client.get("/automations/health", headers=h1).json()
    assert h_stale["worker_heartbeat"] == "stale" and h_stale["scheduled_execution_enabled"] is False
