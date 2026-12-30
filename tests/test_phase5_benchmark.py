"""阶段 5.3 验收测试：E4 离线试点对照（10 案例 x 3 轮）与质量/费用看板权限隔离。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from daily_agent.governance_routes import register_governance_routes
from daily_agent.task_models import TASK_STATUS_COMPLETED, TASK_STATUS_FAILED, TaskStep
from daily_agent.task_store import TaskStore
from daily_agent.tool_governance import IsolationConfig, IsolationEnvironmentGuard, ToolGovernanceManager
from evals.experiments.phase5_parallel_benchmark import run_phase5_benchmark


def test_e4_parallel_benchmark_pilot_metrics():
    report = run_phase5_benchmark(write_outputs=False)
    assert report["single_agent"]["total_runs"] == 30
    assert report["controlled_parallel"]["total_runs"] == 30
    assert report["controlled_parallel"]["completion_rate"] == 1.0
    assert report["delta"]["median_latency_drop_pct"] >= 20.0
    assert report["delta"]["cost_increase_pct"] <= 15.0
    # R18: 离线模拟调度测试不能声称线上试点通过
    assert report["delta"]["scheduling_overhead_check_passed"] is True
    assert report["delta"]["live_pilot_gate_passed"] is False
    assert report["live_model_verified"] is False


def test_governance_dashboard_admin_vs_normal_user_isolation(tmp_path: Path):
    tstore = TaskStore(root=tmp_path / "tasks")
    t1, _ = tstore.create_or_dedupe_task(
        user_id="alice",
        session_id="s1",
        original_goal="月报对比",
        steps=[TaskStep(step_id="read_reports", title="读取月报")],
    )
    _, tok1 = tstore.claim_task(t1.task_id, user_id="alice", worker_id="w1")
    tstore.finish_task(t1.task_id, user_id="alice", lease_token=tok1, status=TASK_STATUS_COMPLETED)

    t2, _ = tstore.create_or_dedupe_task(
        user_id="bob",
        session_id="s2",
        original_goal="财务核算",
        steps=[TaskStep(step_id="emit_excel", title="导出表格")],
    )
    _, tok2 = tstore.claim_task(t2.task_id, user_id="bob", worker_id="w2")
    tstore.finish_task(t2.task_id, user_id="bob", lease_token=tok2, status=TASK_STATUS_FAILED)

    gov = ToolGovernanceManager()
    gov.set_user_allowed_tools("alice", {"read_excel"})
    gov.check_tool_invocation(user_id="alice", project_id=None, task_id=None, tool_id="read_excel")
    gov.check_tool_invocation(user_id="bob", project_id=None, task_id=None, tool_id="read_excel")
    iso = IsolationEnvironmentGuard(IsolationConfig(os_name="Linux", isolation_backend="none", isolation_verified_in_env=False))

    # 普通用户 alice 只能看到自己的 1 条任务与本人审计
    app_user = FastAPI()
    register_governance_routes(
        app_user,
        require_user_dep=lambda: SimpleNamespace(id="alice", role="member"),
        task_store_factory=lambda: tstore,
        governance_manager=gov,
        isolation_guard=iso,
    )
    cu = TestClient(app_user)
    du = cu.get("/governance/dashboard").json()
    assert du["scope"] == "current_user_only" and du["total_tasks"] == 1 and du["completed_tasks"] == 1
    assert du["isolation"]["shell_git_exposed"] is False
    assert cu.get("/governance/audit").json()["total"] == 1

    # 管理员 owner 可看到全量 2 条任务与 2 条审计
    app_admin = FastAPI()
    register_governance_routes(
        app_admin,
        require_user_dep=lambda: SimpleNamespace(id="owner-1", role="owner"),
        task_store_factory=lambda: tstore,
        governance_manager=gov,
        isolation_guard=iso,
    )
    ca = TestClient(app_admin)
    da = ca.get("/governance/dashboard").json()
    assert da["scope"] == "all_users_admin" and da["total_tasks"] == 2 and da["completed_tasks"] == 1
    assert ca.get("/governance/audit").json()["total"] == 2
