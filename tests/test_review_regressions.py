"""Review regressions. Exercise real request dispatch with local files and a recording run store."""
import io
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from daily_agent.api import create_app
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.auth_service import SESSION_COOKIE_NAME
from daily_agent.artifact_versions import DeliverableVersionStore
from daily_agent.artifact_service import ArtifactService
from daily_agent.attachment_service import AttachmentService
from daily_agent.automation_store import AutomationStore
from daily_agent.project_space import ProjectSpaceStore
from daily_agent.task_store import TaskStore, StaleWorkerError
from daily_agent.task_models import TaskBudget
from daily_agent.loop_control import AgentLoopControl
from daily_agent.services.task_dispatch_service import TaskWorkflowDispatcher, is_supported_monthly_report_query
from daily_agent.workflows import monthly_report_workflow as wf
from tests.test_remediation_batch2_p0 import _make_auth, _CountingLifecycleService, _xlsx_bytes


@pytest.fixture
def desk(tmp_path):
    uid = "u1"
    user = AuthenticatedUser(id=uid, email="u1@example.com", display_name="U1", role="member", status="active")
    tasks = TaskStore(root=tmp_path / "tasks")
    projects = ProjectSpaceStore(root=tmp_path / "projects")
    auto = AutomationStore(root=tmp_path / "auto")
    att = AttachmentService(root=tmp_path / "attachments")
    versions = DeliverableVersionStore(root=tmp_path / "versions")
    art = ArtifactService(root=tmp_path / "artifacts", workspace_root=tmp_path / "ws")
    life = _CountingLifecycleService()
    chat = SimpleNamespace()
    app = create_app(
        auth_service=_make_auth({"tok": user}), ask_service=chat,
        task_store=tasks, attachment_service=att, artifact_service=art,
        project_store=projects, automation_store=auto, run_lifecycle_service=life,
        deliverable_version_store=versions,
    )
    c = TestClient(app, headers={"Cookie": f"{SESSION_COOKIE_NAME}=tok"})
    def upload(name, rows):
        return c.post("/attachments", data={"session_id": "s1"}, files={
            "file": (name + ".xlsx", _xlsx_bytes(rows), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        }).json()["id"]
    ids = [upload(name, [[f"D{i}", "华东", x, "元"] for i in range(3)] + [["D3", "华南", y, "元"]])
           for name, x, y in [("A", 10, 10), ("B", 110, 60)]]
    body = dict(query="比较两期月报差额生成 Excel", session_id="s1", attachment_ids=ids)
    def new(project_id=None):
        return tasks.create_or_dedupe_task(user_id=uid, session_id="s1", original_goal=body["query"],
                                          project_id=project_id, steps=wf.build_monthly_report_steps())[0].task_id
    return SimpleNamespace(**locals())


def test_expired_permissions_and_lease(desk):
    d = desk
    pr = d.projects.create_project(owner_user_id="owner", member_user_ids=[d.uid], name="P")
    t = d.new(pr.project_id)
    _, token = d.tasks.claim_task(t, user_id=d.uid, worker_id="w")
    ticket = d.tasks.issue_confirmation(t, user_id=d.uid, lease_token=token, step_id="read_reports",
                                        target="report", args_summary={}, auth_scope="project", summary="确认")
    pr.member_user_ids = []
    d.projects._write_project(pr)
    r = d.c.post(f"/tasks/{t}/confirmations/{ticket.confirmation_id}", json={"approved": True})
    assert r.status_code == 403
    assert d.c.post(f"/tasks/{t}/execute", json={"attachment_ids":d.ids}).status_code == 403
    assert d.c.post(f"/tasks/{t}/cancel").status_code == 403
    with pytest.raises(StaleWorkerError):
        d.tasks.update_step(t, user_id=d.uid, lease_token=token, step_id="read_reports", status="running")


def test_legacy_and_heartbeat(desk):
    desk.auto.record_scheduler_heartbeat(worker_id="worker-other", last_error="other-user-detail")
    assert "other-user-detail" not in desk.c.get("/automations/health").text
    desk.versions.save_version("legacy", filename="test.txt", content=b"demo", run_id="r")
    with pytest.raises(PermissionError):
        desk.versions.download_version("legacy", 1, user_id=desk.uid)


def test_default_write_timeout_does_not_replay():
    calls = []
    def write(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise TimeoutError("lost receipt")
        return "ok"
    result = AgentLoopControl().tool_hook("artifact_create_text", write, {"filename": "test.txt"})
    assert len(calls) == 1 and "VERIFICATION" in result


def test_real_midflight_amendment_and_stream(desk, monkeypatch):
    d = desk
    orig = wf._read_monthly_workbook
    amended = []
    def read(path):
        if not amended:
            t = d.tasks.list_tasks(user_id=d.uid)[0].task_id
            r = d.c.post(f"/tasks/{t}/instructions", json=dict(kind="amend", content="只算华东", client_request_id="east"))
            assert r.status_code == 200
            amended.append(t)
        return orig(path)
    monkeypatch.setattr(wf, "_read_monthly_workbook", read)
    resp = d.c.post("/ask/stream", json=d.body)
    events = [json.loads(line) for line in resp.text.splitlines()]
    result = events[-1]["payload"]["result"]
    assert result["task_id"] == amended[0] and "+300.00" in result["response_text"]
    assert all(e["payload"]["state"]["run_id"] == result["run_id"] for e in events if e["type"]=="status_updated")
    if os.environ.get("REVIEW_STREAM_FILE"):
        Path(os.environ["REVIEW_STREAM_FILE"]).write_text(resp.text)
    aid = result["artifact_ids"][0]
    assert d.c.get(f"/artifacts/{aid}").json()["deliverable_id"] == f"deliv-s1-{amended[0]}"
    versions = d.c.get(f"/deliverables/deliv-s1-{aid}/versions").json()
    assert versions["total"] == 1
    raw, _ = d.art.download_content(aid, user_id=d.uid)
    book = load_workbook(io.BytesIO(raw))
    book.active["E2"] = book.active["E5"] = 99999
    buf = io.BytesIO()
    book.save(buf)
    assert not wf._independent_verify_diff_excel(
        buf.getvalue(), expected_rows=[{"department":f"D{i}", "diff":100} for i in range(3)],
        expected_total_diff=300, required_headers=["部门","大区","A","B","差额"])[0]


def test_stream_cancel_before_delivery(desk, monkeypatch):
    d = desk
    started = []
    original = wf.align
    def align(raw):
        started.append(True)
        return original(raw)
    monkeypatch.setattr(wf, "align", align)
    monkeypatch.setattr(d.life, "is_cancel_requested", lambda *a, **kw: bool(started))
    d.c.post("/ask/stream", json=d.body)
    task, = d.tasks.list_tasks(user_id=d.uid)
    assert started and task.status == "cancelled" and not task.receipts
    assert not list(d.art.workspace_root.rglob("*.xlsx"))


def test_task_endpoint_builds_monthly_plan(desk):
    d = desk
    task = d.c.post("/tasks", json={"session_id": "s1", "original_goal": d.body["query"]}).json()["task"]
    assert [s["step_id"] for s in task["steps"]] == [s.step_id for s in wf.build_monthly_report_steps()]
    response = d.c.post(f"/tasks/{task['task_id']}/execute", json={"attachment_ids": d.ids}).json()
    assert response["status"] == "success" and response["task"]["status"] == "completed"


def test_initial_east_baseline(desk):
    d = desk
    old_b = d.upload("B", [[f"D{i}", "华东", 20, "元"] for i in range(3)] + [["D3", "华南", 60, "元"]])
    response = d.c.post("/ask", json=dict(
        d.body, query="比较两期月报，只算华东，生成 Excel", attachment_ids=[d.ids[0], old_b],
    )).json()
    assert "+30.00" in response["response_text"]


def test_region_direction_and_intent(desk):
    d = desk
    ids = [d.upload(name, [["D0","华东",x,"元"],["D0","华南",y,"元"],["D1","华东",z,"元"]])
           for name,x,y,z in [("X",10,1000,10),("Y",20,1050,12)]]
    for direction, expected in [("B 减 A","+12.00"),("A 减 B","-12.00")]:
        r = d.c.post("/ask", json=dict(d.body,attachment_ids=ids,query=f"比较两期月报，只算华东，按 {direction} 生成 Excel"))
        assert expected in r.json()["response_text"]
    assert not is_supported_monthly_report_query("什么是月报？")


def test_same_label_resume_and_zero_budget(desk):
    d = desk
    runner = wf.MonthlyReportWorkflowRunner(task_store=d.tasks, artifact_service=d.art, workspace_root=d.art.workspace_root)
    a, b = d.tmp_path / "a.xlsx", d.tmp_path / "b.xlsx"
    a.write_bytes(_xlsx_bytes([["D0","华东",10,"元"],["D1","华东",10,"元"]]))
    b.write_bytes(a.read_bytes())
    inputs = wf.MonthlyReportInput("月报","月报",a,b)
    t = d.new()
    runner.run_task(task_id=t,user_id=d.uid,inputs=inputs,stop_after_step="align_depts")
    a.write_bytes(_xlsx_bytes([["D0","华东",1,"元"],["D1","华东",1,"元"]]))
    res = runner.run_task(task_id=t,user_id=d.uid,inputs=inputs)
    assert res.total_diff == 18 and res.verification_passed
    t2,_ = runner.create_task(user_id=d.uid,session_id="s1",goal="月报",budget=TaskBudget(max_replans=0))
    res = runner.run_task(task_id=t2.task_id,user_id=d.uid,inputs=inputs,inject_wrong_total=True)
    assert res.status=="failed" and res.s6_report["repair_attempts"]==0


def test_resume_real_worker_and_bound_inputs(desk):
    d = desk
    t = d.new()
    dispatch = TaskWorkflowDispatcher(task_store=d.tasks,attachment_service=d.att,artifact_service=d.art,
                                      workspace_root_resolver=lambda uid:d.art.workspace_root)
    dispatch.execute_existing_task(task_id=t,user_id=d.uid,attachment_ids=d.ids,stop_after_step="align_depts")
    subprocess.run([sys.executable,"-c",
        "import sys; from pathlib import Path; from daily_agent.task_store import TaskStore; "
        "assert TaskStore(root=Path(sys.argv[1])).claim_task(sys.argv[2],user_id='u1',worker_id='gone')",
        str(d.tasks.root),t],check=True)
    state = d.c.get(f"/tasks/{t}").json()["task"]
    assert state["can_resume"] and "lease_pid" not in state and "lease_host" not in state
    assert all("output_data" not in step for step in state["steps"])
    res = d.c.post(f"/tasks/{t}/execute", json={}).json()
    assert res["status"]=="success" and res["task"]["task_id"]==t


def test_duplicate_requests(desk):
    d = desk
    gate = Barrier(2)
    def call(_):
        gate.wait(timeout=5)
        return d.c.post("/ask",json=dict(d.body,client_request_id="repeat")).json()
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(call, range(2)))
    assert len({r["task_id"] for r in responses})==1
    assert sum(r["deduped"] for r in responses)==1
    assert all(r["status"]!="error" for r in responses)
    assert d.life.user_messages_persisted==1


def test_confirmation_and_wrong_goal(desk):
    d = desk
    def start(goal,confirm):
        plan=d.c.post("/automations",json=dict(name="计划",goal=goal,input_sources=d.ids,
                          requires_confirmation=confirm,rule={"kind":"daily"},enabled=True)).json()
        return d.c.post(f"/automations/{plan['plan_id']}/run-now").json()
    r=start("只列出工作表名称，不要计算差额",False)
    assert r["status"]!="completed"
    r=start("对比两期月报生成 Excel",True)
    assert d.c.get("/automations").json()["items"][0]["deliveries"][0]["confirmation_id"] == r["confirmation_id"]
    url=f"/tasks/{r['task_id']}/confirmations/{r['confirmation_id']}"
    assert d.c.post(url,json={"approved":True}).json()["task"]["status"]=="completed"
    d.c.post(url,json={"approved":True})
    deliveries=d.auto.get_plan(r["plan_id"],user_id=d.uid).deliveries
    assert len(deliveries)==1 and deliveries[0].status=="completed" and deliveries[0].task_id==r["task_id"]


def test_automation_confirmation_rejects_replaced_bytes(desk):
    d = desk
    plan = d.c.post("/automations", json=dict(
        name="计划", goal=d.body["query"], input_sources=d.ids,
        requires_confirmation=True, rule={"kind": "daily"}, enabled=True,
    )).json()
    run = d.c.post(f"/automations/{plan['plan_id']}/run-now").json()
    source = d.att.get(d.ids[1], user_id=d.uid, session_id="s1")
    Path(source.storage_path).write_bytes(_xlsx_bytes([["D0", "华东", 99, "元"]]))
    url = f"/tasks/{run['task_id']}/confirmations/{run['confirmation_id']}"
    assert d.c.post(url, json={"approved": True}).status_code == 409
    assert d.auto.get_plan(plan["plan_id"], user_id=d.uid).deliveries[0].status == "cancelled"
    assert d.tasks.get_task(run["task_id"], user_id=d.uid).status == "cancelled"


def test_pause_resume_revision_queue_and_registration_failure(desk, monkeypatch):
    d = desk
    original = wf._read_monthly_workbook
    calls = []
    def answer(**kw):
        calls.append(kw["query"])
        return SimpleNamespace(execution=SimpleNamespace(status="success", response_text="4"))
    d.chat.run = answer
    paused = []
    def read(path):
        if not paused:
            tid = d.tasks.list_tasks(user_id=d.uid)[0].task_id
            assert d.c.post(f"/tasks/{tid}/pause").status_code == 200
            paused.append(tid)
        return original(path)
    monkeypatch.setattr(wf, "_read_monthly_workbook", read)
    first = d.c.post("/ask", json=d.body).json()
    assert first["task"]["status"] == "paused"
    tid = paused[0]
    for kind, question in [("amend", "只算华东"), ("queue", "2+2等于几")]:
        assert d.c.post(f"/tasks/{tid}/instructions", json=dict(
            kind=kind, client_request_id=kind, content=question)).status_code == 200
    new_b = d.upload("B", [[f"D{i}", "华东", 16, "元"] for i in range(3)] + [["D3", "华南", 100, "元"]])
    res = d.c.post("/ask", json=dict(d.body, task_id=tid, attachment_ids=[d.ids[0], new_b])).json()
    assert "+18.00" in res["response_text"]
    attempts = res["task"]["attempts"]
    assert [a["status"] for a in attempts] == ["paused", "completed"]
    assert all(a["finished_at"] and a["framework_run_id"] for a in attempts)
    assert res["task"]["instructions"][-1]["answer"] == "4"
    d.c.post(f"/tasks/{tid}/execute", json={})
    assert calls == ["2+2等于几"]
    def fail(*a, **kw):
        raise OSError("test")
    monkeypatch.setattr(d.versions, "save_version", fail)
    failed = d.c.post("/ask", json=dict(d.body, client_request_id="failure")).json()
    assert failed["task"]["status"] == "failed" and "版本登记失败" in failed["response_text"]


def test_http_default_agent_runtime(desk, monkeypatch, tmp_path):
    from dataclasses import replace
    from daily_agent.services.agent_service import AskService
    from daily_agent.config import load_settings
    from daily_agent.react_runner import ReactPauseStore
    from tests.test_react_runner import NoopStore, _Event
    from evals.experiments.runner import _ScriptedAgnoExperimentModel
    from daily_agent.context import PromptMessageContext

    d = desk
    project = d.projects.create_project(owner_user_id="owner", member_user_ids=[d.uid],
                                        name="甲", rules=["仅按人民币统计"], allowed_tools=["attachment_outline"])
    d.projects.migrate_session(user_id=d.uid, session_id="s1", target_project_id=project.project_id)
    project = d.projects.get_project(project.project_id, user_id=d.uid)
    settings = replace(load_settings(), model_api_key="offline")
    config = {"fallback_models": ["gpt-4o"]}
    monkeypatch.setattr("daily_agent.chat_runtime.load_config_file", lambda: {"model":config})
    monkeypatch.setattr("daily_agent.agent.load_settings", lambda: settings)
    monkeypatch.setattr("daily_agent.agent.build_model", lambda st: _ScriptedAgnoExperimentModel(id=st.model_id))
    monkeypatch.setattr("daily_agent.agent.MySQLContextBuilder.build_prompt_message_context",
                        lambda *a, **kw: PromptMessageContext(session_context="", history_messages=[],
                                                              cache_epoch="test", summarized_message_count=0))
    store = NoopStore()
    store.add_conversation_message = lambda **kw: None
    service = AskService(settings=settings, store_factory=lambda: store, memory_extractor=lambda *a, **kw: [],
                         skill_gateway=SimpleNamespace(resolve=lambda **k: None, document_skill_context=lambda q:""))
    service.react_runner.pause_store = ReactPauseStore(tmp_path / "pause.json")
    service._safe_ensure_conversation_title = lambda *a, **kw: None
    service._safe_response_constraints = lambda **kw: (None, None, "")
    captured = []
    def stream(agent, query, **kw):
        captured.append(agent)
        if len(captured) == 1:
            return iter([_Event("RunError", "Service is too busy.")])
        return iter([_Event("RunCompleted", "已获取清单")])
    monkeypatch.setattr("daily_agent.react_runner.stream_agent_run", stream)
    monkeypatch.setattr("daily_agent.config.load_config_file", lambda *a, **kw: {"model": config})
    app = create_app(auth_service=_make_auth({"tok": d.user}), ask_service=service,
                     attachment_service=d.att, project_store=d.projects, task_store=d.tasks,
                     run_lifecycle_service=d.life, artifact_service=d.art)
    client = TestClient(app, headers={"Cookie": f"{SESSION_COOKIE_NAME}=tok"})
    body = dict(d.body, query="用 attachment_outline 展示 Excel 工作表清单")
    response = client.post("/ask", json=body)
    assert len(captured) == 2, response.text[:300]
    assert [a.model.id for a in captured] == [settings.model_id, "gpt-4o"]
    agent = captured[-1]
    assert "仅按人民币统计" in str(agent.additional_input)
    assert agent._harness_runtime_audit["tool_audit"]["final_tool_names"] == ["attachment_outline"]
    assert "attachment_outline" in str(agent.instructions)
    assert "artifact_create_text" not in str(agent.instructions)
    agent.model.turns = [
        {"tool_calls": [{"id": "t1", "name": "attachment_outline", "arguments": {"file_id": d.ids[0]}}]},
        {"content": '{"answer":"ok"}'},
    ]
    output = agent.run("查询文件目录")
    assert output.tools and "file_version" in str(output.tools[0].result), output.tools
    hook = agent.tool_hooks[0]
    assert hook("attachment_outline", lambda: "allowed", {}) == "allowed"
    # 通过相同会话切换项目。同名文件中的规则、片段只允许来自当前项目。
    other = d.projects.create_project(owner_user_id="owner", member_user_ids=[d.uid],
                                      name="乙", rules=["仅按美元统计"], allowed_tools=["attachment_outline"])
    for current, marker in [(project, "甲方凭证"), (other, "乙方凭证")]:
        doc = d.projects.ingest_or_update_document(
            current.project_id, user_id=d.uid, title="结算口径", source="口径.pdf",
            sections=[{"location": "第1页", "content": f"工作表清单 {marker}"}],
        )
    def request_context():
        size = len(captured)
        assert client.post("/ask", json=body).status_code == 200
        assert len(captured) == size + 1
        return str(captured[-1].additional_input)
    a = request_context()
    assert "甲方凭证" in a and "乙方凭证" not in a
    d.projects.migrate_session(user_id=d.uid, session_id="s1", target_project_id=other.project_id)
    b = request_context()
    assert "仅按美元统计" in b and "乙方凭证" in b
    assert "仅按人民币统计" not in b and "甲方凭证" not in b
    d.projects.revoke_or_delete_document(other.project_id, doc.doc_id, user_id=d.uid, delete=True)
    assert "乙方凭证" not in request_context()
    d.projects.migrate_session(user_id=d.uid, session_id="s1", target_project_id=project.project_id)
    project = d.projects.get_project(project.project_id, user_id=d.uid)
    # 同一入口传入图片，实际构建的模型应切到支持视觉的备用项。
    import base64
    config["fallback_models"] = ["offline-vision"]
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/w8AAgMBApX9lTAAAAAASUVORK5CYII=")
    pic = client.post("/attachments", data={"session_id":"s1"}, files={"file": ("image.png",png,"image/png")}).json()
    client.post("/ask", json=dict(body, query="描述这张图片", attachment_ids=[pic["id"]]))
    assert captured[-1].model.id == "offline-vision"
    # 真实暂停存储重建待确认状态，检查当次权限和项目，不扩大对后续工具的授权。
    from tests.test_react_runner import _paused_run_output
    pending = _paused_run_output()
    pending.metadata = {"harness_project_id": project.project_id}
    pending.tools[0].tool_name = "read_run_evidence"
    pending.requirements[0].tool_execution.tool_name = "read_run_evidence"
    project.allowed_tools = ["read_run_evidence"]
    d.projects._write_project(project)
    service.react_runner.pause_store.save(user_id=d.uid, session_id="s1", run_output=pending)
    continued = []
    def continuation(agent, **kwargs):
        continued.append(agent)
        return iter([_Event("RunCompleted", "完成")])
    monkeypatch.setattr("daily_agent.react_runner.stream_agent_continuation", continuation)
    client.post("/ask", json=dict(body, query="继续", attachment_ids=[]))
    assert len(continued) == 1
    assert continued[0]._harness_runtime_audit["routing_decision"]["action"] == "resume_pending_task"
    service.react_runner.pause_store.save(user_id=d.uid, session_id="s1", run_output=pending)
    project.allowed_tools = ["attachment_outline"]
    d.projects._write_project(project)
    client.post("/ask", json=dict(body, query="确认", attachment_ids=[]))
    assert len(continued) == 1
    service.react_runner.pause_store.clear(user_id=d.uid, session_id="s1")
    count = len(captured)
    config.update(budget_spent_usd=1, budget_limit_usd=1)
    client.post("/ask", json=body)
    assert len(captured) == count
    project.member_user_ids = []
    d.projects._write_project(project)
    assert "DENIED" in hook("attachment_outline", lambda: "allowed", {})
    assert client.post("/ask", json=dict(body,project_id=project.project_id)).status_code == 403
    assert client.post("/ask", json=body).status_code == 403


def test_project_download_rechecks_after_revocation(desk):
    d = desk
    project = d.projects.create_project(owner_user_id="owner", member_user_ids=[d.uid], name="月报")
    result = d.c.post("/ask", json=dict(d.body, project_id=project.project_id)).json()
    aid = result["artifact_ids"][0]
    path = f"/artifacts/{aid}/download"
    version = f"/deliverables/deliv-s1-{result['task_id']}/versions/1/download"
    assert d.c.get(path).content == d.c.get(version).content
    assert d.c.get(path).status_code == 200
    project.member_user_ids = []
    d.projects._write_project(project)
    assert d.c.get(path).status_code == 404
    assert d.c.get(version).status_code == 403
    assert d.c.get("/artifacts?session_id=s1").json()["items"] == []

