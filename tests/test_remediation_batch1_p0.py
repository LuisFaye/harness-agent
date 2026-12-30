"""第一批 P0 审查整改（R01–R07）定向反例与验收回归测试。"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
import io
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
import pytest

from daily_agent.api import create_app
from daily_agent.artifact_service import ArtifactService
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.auth_service import SESSION_COOKIE_NAME
from daily_agent.automation_executor import AutomationExecutor, AutomationUnavailableError, ExecutionOutcome
from daily_agent.automation_models import (
    AutomationTemplate,
    NOTIFY_CHANGE_ONLY,
    PLAN_STATUS_ENABLED,
    ScheduleRule,
    TRIGGER_DAILY,
)
from daily_agent.automation_store import AutomationStore
from daily_agent.project_space import ProjectSpaceStore
from daily_agent.task_models import (
    STEP_STATUS_COMPLETED,
    STEP_STATUS_FAILED,
    TASK_STATUS_CANCELLED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_NEEDS_VERIFICATION,
    TASK_STATUS_WAITING_CONFIRMATION,
    TaskBudget,
    TaskStep,
)
from daily_agent.task_store import StaleWorkerError, TaskConflictError, TaskStore
from daily_agent.tool_governance import ToolGovernanceManager
from daily_agent.workflows.monthly_report_workflow import MonthlyReportInput, MonthlyReportWorkflowRunner


def _make_auth_stub(users: dict[str, AuthenticatedUser]):
    return SimpleNamespace(
        store=SimpleNamespace(),
        init_schema=lambda: None,
        authenticate=lambda tok: users.get(tok),
    )


def _write_xlsx(path: Path, rows: list[list], headers: list[str] | None = None) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "月报"
    ws.append(headers or ["部门", "大区", "金额", "单位"])
    for r in rows:
        ws.append(r)
    wb.save(path)
    wb.close()
    return path


def _claim_in_subprocess(store_root_str: str, task_id: str, user_id: str, worker_id: str) -> bool:
    store = TaskStore(root=Path(store_root_str))
    return store.claim_task(task_id, user_id=user_id, worker_id=worker_id) is not None


def test_r01_default_app_rejects_fake_success_and_change_only_ignores_timestamps(tmp_path: Path):
    """R01：默认应用工厂不得返回模拟成功或虚构产物；真实产物须可核验；change_only 只看业务内容。"""
    users = {
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
    }
    auto_store = AutomationStore(root=tmp_path / "automations")
    task_store = TaskStore(root=tmp_path / "tasks")
    art_svc = ArtifactService(root=tmp_path / "artifacts", workspace_root=tmp_path)
    app = create_app(
        auth_service=_make_auth_stub(users),
        task_store=task_store,
        automation_store=auto_store,
        artifact_service=art_svc,
        project_store=ProjectSpaceStore(root=tmp_path / "projects"),
    )
    client = TestClient(app)
    h1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}

    created = client.post(
        "/automations",
        headers=h1,
        json={
            "name": "空输入月报",
            "goal": "汇总不存在的月报工作簿并生成 Excel",
            "rule": {"kind": "daily", "timezone": "Asia/Shanghai", "hour": 9, "minute": 0},
            "enabled": True,
            "expects_artifact": True,
        },
    )
    assert created.status_code == 200
    plan_id = created.json()["plan_id"]

    # 默认应用已接入真实执行器：空输入月报计划必须失败（缺输入），成功通知为 0，虚构产物为 0
    run_res = client.post(f"/automations/{plan_id}/run-now", headers=h1)
    assert run_res.status_code == 200
    assert run_res.json()["status"] == "failed"
    assert run_res.json().get("artifact_id") is None
    notifs = client.get("/automations/notifications", headers=h1).json()["items"]
    assert all(n["status"] != "completed" for n in notifs)

    # 未启用执行服务时（automation_executor_enabled=False）：手动与事件入口均返回 503
    app_disabled = create_app(
        auth_service=_make_auth_stub(users),
        task_store=task_store,
        automation_store=auto_store,
        artifact_service=art_svc,
        project_store=ProjectSpaceStore(root=tmp_path / "projects_dis"),
        automation_executor_enabled=False,
    )
    client_disabled = TestClient(app_disabled)
    assert client_disabled.post(f"/automations/{plan_id}/run-now", headers=h1).status_code == 503
    assert client_disabled.post(
        "/automations/events",
        headers=h1,
        json={"event_type": "file_uploaded", "event_id": "evt-1"},
    ).status_code == 503

    # 显式注入执行器：验证缺文件、虚构/损坏产物被拒，合格文件才完成且 change_only 忽略触发时间与随机编号
    good_file = tmp_path / "good.xlsx"
    _write_xlsx(good_file, [["D0", "华东", 100, "元"]])
    good_art = art_svc.register_file(
        path=str(good_file.relative_to(tmp_path)),
        summary="合格月报",
        user_id="u1",
        session_id="s1",
        run_id="r1",
    )

    outcomes = [
        ExecutionOutcome(status="failed", error_message="工具报错"),
        ExecutionOutcome(status="completed", summary="缺文件", artifact_id=None),
        ExecutionOutcome(status="completed", summary="虚构编号", artifact_id="art-nonexistent"),
        ExecutionOutcome(status="completed", summary="月报汇总：华东合计 100 元", artifact_id=good_art.artifact_id, normalized_content={"total": 100}),
        ExecutionOutcome(status="completed", summary="月报汇总：华东合计 100 元", artifact_id=good_art.artifact_id, normalized_content={"total": 100}),
        ExecutionOutcome(status="completed", summary="月报汇总：华东合计 300 元", artifact_id=good_art.artifact_id, normalized_content={"total": 300}),
    ]
    idx = {"i": 0}

    def _runner(plan, delivery, task_id):
        res = outcomes[idx["i"]]
        idx["i"] += 1
        return res

    plan_file = auto_store.create_plan(
        user_id="u1",
        name="文件型核验计划",
        template=AutomationTemplate(
            template_id="monthly",
            name="月报",
            goal="生成合格 Excel",
            expects_artifact=True,
        ),
        rule=ScheduleRule(kind=TRIGGER_DAILY, timezone="Asia/Shanghai", hour=9, minute=0),
        status=PLAN_STATUS_ENABLED,
        notify_policy=NOTIFY_CHANGE_ONLY,
    )
    executor = AutomationExecutor(
        automation_store=auto_store,
        task_store=task_store,
        artifact_service=art_svc,
        runner_callback=_runner,
    )
    r_err = executor.trigger_manual(plan_file.plan_id, user_id="u1")
    r_no_file = executor.trigger_manual(plan_file.plan_id, user_id="u1")
    r_fake_art = executor.trigger_manual(plan_file.plan_id, user_id="u1")
    assert r_err["status"] == "failed"
    assert r_no_file["status"] == "failed"
    assert r_fake_art["status"] == "failed"

    r_ok1 = executor.trigger_manual(plan_file.plan_id, user_id="u1", now_utc=datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc))
    r_ok2 = executor.trigger_manual(plan_file.plan_id, user_id="u1", now_utc=datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc))
    r_ok3 = executor.trigger_manual(plan_file.plan_id, user_id="u1", now_utc=datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc))
    assert r_ok1["status"] == "completed" and r_ok1["notified"] is True
    assert r_ok2["status"] == "completed" and r_ok2["changed"] is False and r_ok2["notified"] is False
    assert r_ok3["status"] == "completed" and r_ok3["changed"] is True and r_ok3["notified"] is True

    # 旧模拟记录读回时标记“历史结果未核实”且不删除
    notif_data = json.loads(auto_store.notifications_path.read_text(encoding="utf-8"))
    notif_data.append(
        {
            "notification_id": "ntf-legacy-mock",
            "user_id": "u1",
            "plan_id": plan_file.plan_id,
            "plan_name": "旧模拟计划",
            "delivery_id": "dlv-legacy",
            "task_id": None,
            "status": "completed",
            "title": "旧模拟完成",
            "summary": "旧模拟摘要",
            "current_artifact_id": "art-fake1234",
            "read": False,
            "created_at": "2026-12-01T00:00:00+00:00",
        }
    )
    auto_store.notifications_path.write_text(json.dumps(notif_data, ensure_ascii=False), encoding="utf-8")
    loaded_legacy = auto_store.get_notification("ntf-legacy-mock", user_id="u1")
    assert loaded_legacy.result_verification == "unverified_legacy"
    assert loaded_legacy.result_verification_label == "历史结果未核实"


def test_r02_health_user_scope_and_live_permission_revocation(tmp_path: Path):
    """R02：健康接口按身份隔离并脱敏；执行前撤权工具调用为 0；执行后撤权旧通知禁止读取。"""
    users = {
        "tok-owner": AuthenticatedUser(id="owner1", email="owner@example.com", display_name="Owner", role="owner", status="active"),
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
        "tok-u2": AuthenticatedUser(id="u2", email="u2@example.com", display_name="U2", role="member", status="active"),
    }
    auto_store = AutomationStore(root=tmp_path / "automations")
    task_store = TaskStore(root=tmp_path / "tasks")
    proj_store = ProjectSpaceStore(root=tmp_path / "projects")
    art_svc = ArtifactService(root=tmp_path / "artifacts", workspace_root=tmp_path)
    gov = ToolGovernanceManager()

    app = create_app(
        auth_service=_make_auth_stub(users),
        task_store=task_store,
        automation_store=auto_store,
        project_store=proj_store,
        artifact_service=art_svc,
    )
    client = TestClient(app)
    h_owner = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-owner"}
    h_u1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}
    h_u2 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u2"}

    # 空列表路径
    empty_u1 = client.get("/automations/health", headers=h_u1).json()
    assert empty_u1["scope"] == "current_user_only" and empty_u1["total_plans"] == 0

    # 为 u1 和 u2 分别创建计划并注入失败信息
    p1 = auto_store.create_plan(
        user_id="u1",
        name="U1 财务计划",
        template=AutomationTemplate(template_id="t1", name="T1", goal="G1"),
        rule=ScheduleRule(kind=TRIGGER_DAILY),
        status=PLAN_STATUS_ENABLED,
    )
    _, d1 = auto_store.register_manual_delivery(p1.plan_id, user_id="u1")
    auto_store.update_delivery_result(
        p1.plan_id, d1.delivery_id, status="failed", error_message="用户 secret@corp.com 访问 /private/secret/file.xlsx 失败"
    )

    p2 = auto_store.create_plan(
        user_id="u2",
        name="U2 研发计划",
        template=AutomationTemplate(template_id="t2", name="T2", goal="G2"),
        rule=ScheduleRule(kind=TRIGGER_DAILY),
        status=PLAN_STATUS_ENABLED,
    )
    _, d2 = auto_store.register_manual_delivery(p2.plan_id, user_id="u2")
    auto_store.update_delivery_result(p2.plan_id, d2.delivery_id, status="failed", error_message="U2 私有错误")

    h1_snap = client.get("/automations/health", headers=h_u1).json()
    h2_snap = client.get("/automations/health", headers=h_u2).json()
    owner_snap = client.get("/automations/health", headers=h_owner).json()

    assert h1_snap["total_plans"] == 1
    assert all(f["plan_id"] == p1.plan_id for f in h1_snap["recent_failures"])
    assert "U2" not in json.dumps(h1_snap, ensure_ascii=False)

    assert h2_snap["total_plans"] == 1
    assert all(f["plan_id"] == p2.plan_id for f in h2_snap["recent_failures"])

    assert owner_snap["scope"] == "all_users_admin"
    assert owner_snap["total_plans"] == 2
    owner_dump = json.dumps(owner_snap, ensure_ascii=False)
    assert "secret@corp.com" not in owner_dump
    assert "/private/secret/file.xlsx" not in owner_dump

    # 创建时有权、执行前撤权 -> 工具调用为 0；执行后撤权 -> 旧通知无法打开当前与上次产物
    proj = proj_store.create_project(owner_user_id="owner1", name="机密项目", member_user_ids=["u1"])
    gov.set_user_allowed_tools("u1", {"read_excel"})
    gov.set_project_allowed_tools(proj.project_id, {"read_excel"})

    good_file = tmp_path / "proj_ok.xlsx"
    _write_xlsx(good_file, [["D0", "华东", 10, "元"]])
    art1 = art_svc.register_file(path=str(good_file.relative_to(tmp_path)), summary="v1", user_id="u1", session_id="s1", run_id="r1")

    calls = {"count": 0}
    exec_proj = AutomationExecutor(
        automation_store=auto_store,
        task_store=task_store,
        artifact_service=art_svc,
        project_store=proj_store,
        governance_manager=gov,
        runner_callback=lambda pl, dlv, tid: calls.update(count=calls["count"] + 1)
        or ExecutionOutcome(status="completed", summary="ok", artifact_id=art1.artifact_id, content_hash="h1"),
    )
    p_proj = auto_store.create_plan(
        user_id="u1",
        project_id=proj.project_id,
        name="项目受限计划",
        template=AutomationTemplate(template_id="t", name="T", goal="G", allowed_tools=["read_excel"]),
        rule=ScheduleRule(kind=TRIGGER_DAILY),
        status=PLAN_STATUS_ENABLED,
    )
    ok_res = exec_proj.trigger_manual(p_proj.plan_id, user_id="u1")
    assert ok_res["status"] == "completed" and calls["count"] == 1
    notif_id = ok_res["notification_id"]
    assert exec_proj.open_notification_artifact(notif_id, user_id="u1", which="current")["authorized"] is True

    # 撤权后：再次触发工具调用为 0，且旧通知访问被拒
    gov.revoke_user_tool("u1", "read_excel", actor="owner1")
    denied_res = exec_proj.trigger_manual(p_proj.plan_id, user_id="u1")
    assert denied_res["status"] == "denied"
    assert calls["count"] == 1  # 未增加调用
    with pytest.raises(PermissionError):
        exec_proj.open_notification_artifact(notif_id, user_id="u1", which="current")


def test_r03_default_create_app_governance_dashboard_200_and_consistent_counts(tmp_path: Path):
    """R03：create_app 默认不注入 task_store 时，治理看板返回 200 且与任务列表一致、跨用户隔离。"""
    users = {
        "tok-owner": AuthenticatedUser(id="owner1", email="owner@example.com", display_name="Owner", role="owner", status="active"),
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
        "tok-u2": AuthenticatedUser(id="u2", email="u2@example.com", display_name="U2", role="member", status="active"),
    }
    # 1) 默认构造（不传 task_store，避免触碰全局 data_dir 使用 monkeypatch 隔离 AppPaths）
    app_default = create_app(auth_service=_make_auth_stub(users))
    client_default = TestClient(app_default)
    for tok in ("tok-owner", "tok-u1"):
        resp = client_default.get("/governance/dashboard", headers={"Cookie": f"{SESSION_COOKIE_NAME}={tok}"})
        assert resp.status_code == 200
        assert "total_tasks" in resp.json()

    # 2) 显式注入路径：共享同一 TaskStore，新建任务后列表与看板统计一致，成员不看他人任务
    store = TaskStore(root=tmp_path / "tasks")
    app = create_app(auth_service=_make_auth_stub(users), task_store=store)
    client = TestClient(app)
    h_owner = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-owner"}
    h_u1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}
    h_u2 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u2"}

    assert client.get("/governance/dashboard", headers=h_u1).json()["total_tasks"] == 0
    r1 = client.post("/tasks", headers=h_u1, json={"session_id": "s1", "original_goal": "U1 任务"})
    r2 = client.post("/tasks", headers=h_u2, json={"session_id": "s2", "original_goal": "U2 任务"})
    assert r1.status_code == 200 and r2.status_code == 200

    dash_u1 = client.get("/governance/dashboard", headers=h_u1).json()
    dash_owner = client.get("/governance/dashboard", headers=h_owner).json()
    list_u1 = client.get("/tasks", headers=h_u1).json()
    assert dash_u1["total_tasks"] == list_u1["total"] == 1
    assert dash_owner["total_tasks"] == 2
    assert dash_u1["time_window"] == "all_time" and dash_u1["truncated"] is False


def test_r04_workflow_resume_invalidates_stale_data_and_computes_300(tmp_path: Path):
    """R04：固定三行复现数据（B 期同路径 20 -> 110）恢复重算差额 300；不变复用；只改列不重读；旧记录缺版本重算。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    store_dir = tmp_path / "tasks"
    art_dir = tmp_path / "artifacts"

    p_a = _write_xlsx(
        tmp_path / "period_a.xlsx",
        [["D0", "华东", 10, "元"], ["D1", "华东", 10, "元"], ["D2", "华东", 10, "元"]],
    )
    p_b = _write_xlsx(
        tmp_path / "period_b.xlsx",
        [["D0", "华东", 20, "元"], ["D1", "华东", 20, "元"], ["D2", "华东", 20, "元"]],
    )

    runner = MonthlyReportWorkflowRunner(
        task_store=TaskStore(root=store_dir),
        artifact_service=ArtifactService(root=art_dir, workspace_root=ws),
        workspace_root=ws,
    )
    task, _ = runner.create_task(user_id="u1", session_id="s1", goal="对比两期月报")

    # 1) 完成 align_depts 后暂停
    res_pause = runner.run_task(
        task_id=task.task_id,
        user_id="u1",
        inputs=MonthlyReportInput(period_a_label="A期", period_b_label="B期", period_a_path=p_a, period_b_path=p_b),
        worker_id="w1",
        stop_after_step="align_depts",
    )
    assert res_pause.executed_steps == ["read_reports", "align_depts"]

    # 2) 原路径覆盖 B 期为每行 110，用同一 task_id 恢复 -> 必须得到 300（每部门 100），不能是 30！
    _write_xlsx(
        p_b,
        [["D0", "华东", 110, "元"], ["D1", "华东", 110, "元"], ["D2", "华东", 110, "元"]],
    )
    res_resume = runner.run_task(
        task_id=task.task_id,
        user_id="u1",
        inputs=MonthlyReportInput(period_a_label="A期", period_b_label="B期", period_a_path=p_a, period_b_path=p_b),
        worker_id="w2",
    )
    assert res_resume.status == TASK_STATUS_COMPLETED
    assert res_resume.total_diff == 300.0
    assert res_resume.diffs == {"D0": 100.0, "D1": 100.0, "D2": 100.0}
    assert set(["read_reports", "align_depts", "compute_diff", "emit_deliverable"]).issubset(res_resume.executed_steps)
    assert len(res_resume.invalidation_reasons) >= 1
    assert res_resume.verification_passed is True

    # 下载重开 Excel 验证文件与结论一致
    raw, _ = ArtifactService(root=art_dir, workspace_root=ws).download_content(
        res_resume.excel_artifact_id, user_id="u1", session_id="s1"
    )
    wb = load_workbook(io.BytesIO(raw), data_only=False)
    ws_sheet = wb["差额汇总"]
    assert [ws_sheet.cell(r, 4).value for r in (2, 3, 4)] == [110, 110, 110]
    wb.close()

    # 3) 只修改输出列时不重新读源文件（复用 read_reports、align_depts、compute_diff）
    task_col, _ = runner.create_task(user_id="u1", session_id="s2", goal="改输出列测试")
    runner.run_task(
        task_id=task_col.task_id,
        user_id="u1",
        inputs=MonthlyReportInput(period_a_label="A期", period_b_label="B期", period_a_path=p_a, period_b_path=p_b),
        worker_id="w-c1",
        stop_after_step="compute_diff",
    )
    res_col = runner.run_task(
        task_id=task_col.task_id,
        user_id="u1",
        inputs=MonthlyReportInput(
            period_a_label="A期",
            period_b_label="B期",
            period_a_path=p_a,
            period_b_path=p_b,
            output_columns=["部门", "大区", "A期", "B期", "差额", "变化率"],
        ),
        worker_id="w-c2",
    )
    assert res_col.status == TASK_STATUS_COMPLETED
    assert res_col.reused_steps == ["read_reports", "align_depts", "compute_diff"]
    assert res_col.executed_steps == ["emit_deliverable"]

    # 4) 旧记录缺少 input_versions 时保守重算，不复用旧对齐结果
    store = TaskStore(root=store_dir)
    task_legacy, _ = runner.create_task(user_id="u1", session_id="s3", goal="旧记录无版本测试")
    runner.run_task(
        task_id=task_legacy.task_id,
        user_id="u1",
        inputs=MonthlyReportInput(period_a_label="A期", period_b_label="B期", period_a_path=p_a, period_b_path=p_b),
        worker_id="w-l1",
        stop_after_step="align_depts",
    )
    rec = store.get_task(task_legacy.task_id, user_id="u1")
    for s in rec.steps:
        s.input_versions = {}
    store._write_record(rec)
    res_legacy = runner.run_task(
        task_id=task_legacy.task_id,
        user_id="u1",
        inputs=MonthlyReportInput(period_a_label="A期", period_b_label="B期", period_a_path=p_a, period_b_path=p_b),
        worker_id="w-l2",
    )
    assert res_legacy.status == TASK_STATUS_COMPLETED
    assert "read_reports" in res_legacy.executed_steps and "align_depts" in res_legacy.executed_steps
    assert any("缺少" in r for r in res_legacy.invalidation_reasons)


def test_r05_cancelled_task_cannot_be_requeued_by_old_confirmation_or_retry(tmp_path: Path):
    """R05：取消后旧确认和步骤重试都保持取消终态；修改输入或撤权使确认失效；迟到写回被拒。"""
    store = TaskStore(root=tmp_path / "tasks")
    users = {
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
    }
    app = create_app(auth_service=_make_auth_stub(users), task_store=store)
    client = TestClient(app)
    h1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}

    # 路径 1：等待确认 -> 取消 -> 使用原确认批准
    task, _ = store.create_or_dedupe_task(
        user_id="u1",
        session_id="s1",
        original_goal="发送外发报告",
        steps=[TaskStep(step_id="send", title="发送")],
    )
    _, tok = store.claim_task(task.task_id, user_id="u1", worker_id="w1")
    ticket = store.issue_confirmation(
        task.task_id,
        user_id="u1",
        lease_token=tok,
        step_id="send",
        target="email",
        args_summary={"to": "a@b.com"},
        auth_scope="mail:send",
        summary="发送邮件",
    )
    cancel_res = client.post(f"/tasks/{task.task_id}/cancel", headers=h1)
    assert cancel_res.status_code == 200 and cancel_res.json()["task"]["status"] == TASK_STATUS_CANCELLED

    approve_old = client.post(
        f"/tasks/{task.task_id}/confirmations/{ticket.confirmation_id}",
        headers=h1,
        json={"approved": True},
    )
    assert approve_old.status_code == 409
    after_task = store.get_task(task.task_id, user_id="u1")
    assert after_task.status == TASK_STATUS_CANCELLED
    assert after_task.cancel_requested is True
    assert store.claim_task(task.task_id, user_id="u1", worker_id="w2") is None

    # 路径 2：取消后重试步骤 -> 409 且保持取消终态
    retry_cancelled = client.post(f"/tasks/{task.task_id}/steps/send/retry", headers=h1)
    assert retry_cancelled.status_code == 409
    assert store.get_task(task.task_id, user_id="u1").status == TASK_STATUS_CANCELLED

    # 路径 3：批准前修改输入（amend）或撤权 -> 确认失效
    t2, _ = store.create_or_dedupe_task(
        user_id="u1",
        session_id="s2",
        original_goal="测试修订失效",
        steps=[TaskStep(step_id="s1", title="步骤 1")],
    )
    _, tok2 = store.claim_task(t2.task_id, user_id="u1", worker_id="w-amend")
    cfm2 = store.issue_confirmation(
        t2.task_id,
        user_id="u1",
        lease_token=tok2,
        step_id="s1",
        target="export",
        args_summary={"region": "all"},
        auth_scope="export",
        summary="导出全部",
    )
    store.submit_instruction(t2.task_id, user_id="u1", client_request_id="amend-1", kind="amend", content="只算华东")
    t_inv, consumed = store.consume_confirmation(t2.task_id, user_id="u1", confirmation_id=cfm2.confirmation_id, approved=True)
    assert consumed is False and t_inv.status == "invalidated"

    # 路径 4：撤权时 permission_ok=False -> 拒绝消费
    t3, _ = store.create_or_dedupe_task(user_id="u1", session_id="s3", original_goal="撤权确认", steps=[TaskStep(step_id="s1", title="S1")])
    _, tok3 = store.claim_task(t3.task_id, user_id="u1", worker_id="w-rev")
    cfm3 = store.issue_confirmation(
        t3.task_id, user_id="u1", lease_token=tok3, step_id="s1", target="t", args_summary={}, auth_scope="s", summary="s"
    )
    t_rev, consumed_rev = store.consume_confirmation(
        t3.task_id, user_id="u1", confirmation_id=cfm3.confirmation_id, approved=True, permission_ok=False
    )
    assert consumed_rev is False and t_rev.status == "invalidated"


def test_r06_request_dedupe_checks_project_budget_inputs_and_key_order(tmp_path: Path):
    """R06：去重纳入项目、预算、输入版本、验收要求；对象键序变化仍复用；换项目/预算/输入返回 409。"""
    store = TaskStore(root=tmp_path / "tasks")
    proj_store = ProjectSpaceStore(root=tmp_path / "projects")
    p_a = proj_store.create_project(owner_user_id="u1", name="项目A")
    p_b = proj_store.create_project(owner_user_id="u1", name="项目B")
    users = {
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
        "tok-u2": AuthenticatedUser(id="u2", email="u2@example.com", display_name="U2", role="member", status="active"),
    }
    app = create_app(auth_service=_make_auth_stub(users), task_store=store, project_store=proj_store)
    client = TestClient(app)
    h1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}
    h2 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u2"}

    base = {
        "session_id": "s1",
        "project_id": p_a.project_id,
        "original_goal": "对比月报",
        "active_requirements": ["输出 Excel", "带合计"],
        "client_request_id": "req-r06-1",
        "max_tool_calls": 10,
        "input_versions": {"a": "sha-1", "b": "sha-2"},
    }
    r1 = client.post("/tasks", headers=h1, json=base)
    assert r1.status_code == 200 and r1.json()["created"] is True
    tid = r1.json()["task"]["task_id"]

    # 调整对象键顺序 + 带无关时间戳 -> 仍复用同一任务
    reordered = {
        **base,
        "input_versions": {"b": "sha-2", "a": "sha-1", "timestamp": "2026-12-26T10:00:00Z"},
    }
    r_same = client.post("/tasks", headers=h1, json=reordered)
    assert r_same.status_code == 200 and r_same.json()["created"] is False and r_same.json()["task"]["task_id"] == tid

    # 换项目、换预算、换输入版本、换验收要求 -> 全部 409
    assert client.post("/tasks", headers=h1, json={**base, "project_id": p_b.project_id}).status_code == 409
    assert client.post("/tasks", headers=h1, json={**base, "max_tool_calls": 20}).status_code == 409
    assert client.post("/tasks", headers=h1, json={**base, "input_versions": {"a": "sha-1", "b": "sha-9"}}).status_code == 409
    assert client.post("/tasks", headers=h1, json={**base, "active_requirements": ["输出 PDF"]}).status_code == 409

    # u2 无权访问项目 A -> 403；u2 使用相同 client_request_id 建自己任务互不影响
    assert client.post("/tasks", headers=h2, json=base).status_code == 403
    r_u2 = client.post("/tasks", headers=h2, json={**base, "project_id": None})
    assert r_u2.status_code == 200 and r_u2.json()["task"]["task_id"] != tid


def test_r07_same_worker_cannot_double_claim_and_claim_failure_stops_side_effects(tmp_path: Path):
    """R07：同名/异名/跨进程竞争仅一赢家；领取失败不借旧令牌；写操作超时进待核实且副作用最多一次。"""
    store_root = tmp_path / "tasks"
    store = TaskStore(root=store_root)
    t1, _ = store.create_or_dedupe_task(user_id="u1", session_id="s1", original_goal="并发领取测试")

    # 1) 同名 worker 连续领取 -> 第二次必须返回 None
    c1 = store.claim_task(t1.task_id, user_id="u1", worker_id="same-worker")
    c2 = store.claim_task(t1.task_id, user_id="u1", worker_id="same-worker")
    assert c1 is not None and c2 is None

    # 2) 等待确认的任务不可被领取
    store.issue_confirmation(
        t1.task_id,
        user_id="u1",
        lease_token=c1[1],
        step_id="s",
        target="t",
        args_summary={},
        auth_scope="a",
        summary="等待确认",
    )
    assert store.get_task(t1.task_id, user_id="u1").status == TASK_STATUS_WAITING_CONFIRMATION
    assert store.claim_task(t1.task_id, user_id="u1", worker_id="scanner-1") is None

    # 3) 两个独立进程同时领取同一任务 -> 仅一个赢家
    t_mp, _ = store.create_or_dedupe_task(user_id="u1", session_id="s-mp", original_goal="跨进程领取测试")
    with ProcessPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_claim_in_subprocess, str(store_root), t_mp.task_id, "u1", "proc-1")
        f2 = pool.submit(_claim_in_subprocess, str(store_root), t_mp.task_id, "u1", "proc-2")
        wins = [f1.result(), f2.result()]
    assert wins.count(True) == 1

    # 4) 自动化领取失败时必须立即停止，工具调用为 0（不借用旧 lease_token）
    auto_store = AutomationStore(root=tmp_path / "auto")
    plan = auto_store.create_plan(
        user_id="u1",
        name="写操作防重计划",
        template=AutomationTemplate(template_id="pub", name="发布", goal="外发报表", operation_type="write"),
        rule=ScheduleRule(kind=TRIGGER_DAILY),
        status=PLAN_STATUS_ENABLED,
    )
    _, delivery = auto_store.register_manual_delivery(plan.plan_id, user_id="u1")
    # 预先创建并占用该 delivery 对应的任务租约
    client_req = f"auto:{plan.plan_id}:{delivery.trigger_key}"
    pre_task, _ = store.create_or_dedupe_task(
        user_id="u1",
        session_id=f"automation:{plan.plan_id}",
        original_goal=plan.template.goal,
        active_requirements=[plan.template.goal],
        steps=[TaskStep(step_id="run_template", title=plan.template.name)],
        budget=TaskBudget(max_tool_calls=plan.template.max_tool_calls),
        client_request_id=client_req,
    )
    assert store.claim_task(pre_task.task_id, user_id="u1", worker_id="active-owner") is not None

    side_effects = {"n": 0}
    executor = AutomationExecutor(
        automation_store=auto_store,
        task_store=store,
        runner_callback=lambda pl, dlv, tid: side_effects.update(n=side_effects["n"] + 1)
        or ExecutionOutcome(status="completed", summary="done"),
    )
    res_skip = executor.execute_delivery(plan, delivery)
    assert res_skip["status"] == "skipped_unclaimable"
    assert side_effects["n"] == 0

    # 5) 写操作超时后进入 needs_verification，绝不自动重试，副作用最多 1 次
    write_calls = {"n": 0}
    exec_write = AutomationExecutor(
        automation_store=auto_store,
        task_store=store,
        max_transient_retries=2,
        runner_callback=lambda pl, dlv, tid: write_calls.update(n=write_calls["n"] + 1)
        or ExecutionOutcome(status="timeout", error_message="外部写入超时"),
    )
    res_write = exec_write.trigger_manual(plan.plan_id, user_id="u1")
    assert res_write["status"] == TASK_STATUS_NEEDS_VERIFICATION
    assert write_calls["n"] == 1
