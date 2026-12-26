"""阶段 5.1 验收测试（E1、E2）：多人权限交集、Skill 升级审批/回退、实时撤权与 Linux 隔离守卫。"""

from __future__ import annotations

from pathlib import Path

from daily_agent.tool_governance import (
    IsolationConfig,
    IsolationEnvironmentGuard,
    ToolGovernanceManager,
)


def test_e1_multi_user_project_intersection_skill_upgrade_hold_and_live_revocation():
    """E1：两用户两项目权限交集、升级新增权限不自动放开、撤权后在途调用前停止、审计可查。"""
    gov = ToolGovernanceManager()
    gov.set_user_allowed_tools("alice", {"read_excel", "query_sql", "export_pdf"})
    gov.set_user_allowed_tools("bob", {"read_excel"})
    gov.set_project_allowed_tools("proj-a", {"read_excel", "query_sql"})
    gov.set_project_allowed_tools("proj-b", {"read_excel", "export_pdf"})
    gov.set_task_allowed_tools("task-1", {"read_excel", "query_sql"})

    # 1) 交集核验：alice 在 proj-a/task-1 可用 query_sql，bob 不可用；alice 在 proj-a 不可用 export_pdf
    ok_a, _ = gov.check_tool_invocation(user_id="alice", project_id="proj-a", task_id="task-1", tool_id="query_sql")
    ok_b, _ = gov.check_tool_invocation(user_id="bob", project_id="proj-a", task_id="task-1", tool_id="query_sql")
    ok_pdf, _ = gov.check_tool_invocation(user_id="alice", project_id="proj-a", task_id="task-1", tool_id="export_pdf")
    assert ok_a is True and ok_b is False and ok_pdf is False

    # 2) Skill 升级新增权限：绝不自动放开，原 v1.0.0 保持激活；批准后生效，且支持回退至 v1.0.0
    r1 = gov.register_or_upgrade_skill(
        skill_id="monthly-compare",
        version="1.0.0",
        source="internal/skills",
        input_contract={"files": "list[str]"},
        required_tools=["read_excel"],
        required_permissions=["file:read"],
    )
    assert r1["activated"] is True and gov.get_active_skill("monthly-compare").version == "1.0.0"

    r2 = gov.register_or_upgrade_skill(
        skill_id="monthly-compare",
        version="2.0.0",
        source="internal/skills",
        input_contract={"files": "list[str]", "notify": "bool"},
        required_tools=["read_excel", "send_email"],
        required_permissions=["file:read", "mail:send"],
    )
    assert r2["activated"] is False
    assert r2["added_permissions"] == ["mail:send"]
    assert gov.get_active_skill("monthly-compare").version == "1.0.0"

    gov.approve_skill_version("monthly-compare", "2.0.0")
    assert gov.get_active_skill("monthly-compare").version == "2.0.0"
    rolled = gov.rollback_skill("monthly-compare")
    assert rolled.version == "1.0.0"

    # 3) 撤权后在途任务在下一次调用前立即停止，且审计日志可查（普通用户只看本人记录，管理员看全量）
    gov.revoke_user_tool("alice", "query_sql", actor="sec-admin")
    ok_after, reason = gov.check_tool_invocation(
        user_id="alice",
        project_id="proj-a",
        task_id="task-1",
        tool_id="query_sql",
        is_resume=True,
    )
    assert ok_after is False and "拦截" in reason
    alice_audits = gov.list_audit_entries(user_id="alice", is_admin=False)
    bob_audits = gov.list_audit_entries(user_id="bob", is_admin=False)
    admin_audits = gov.list_audit_entries(is_admin=True)
    assert any(a["decision"] == "revoked_stop" for a in alice_audits)
    assert all(a["user_id"] == "bob" for a in bob_audits)
    assert len(admin_audits) > len(alice_audits)


def test_e2_linux_unverified_isolation_disables_shell_and_verified_sandbox_enforces_limits(tmp_path: Path):
    """E2：未配置隔离的 Linux 不暴露受控 Shell/Git；隔离环境验证合法读写、路径穿越拦截、超限终止与清理。"""
    # 1) 未配置隔离环境的 Linux 部署 -> 强制禁用且不得标为可部署
    linux_unverified = IsolationEnvironmentGuard(
        IsolationConfig(os_name="Linux", isolation_backend="none", isolation_verified_in_env=False)
    )
    st_linux = linux_unverified.capability_status()
    assert st_linux["shell_git_exposed"] is False
    assert st_linux["deployable"] is False
    assert "禁止回退宿主机" in st_linux["reason"]
    exec_disabled = linux_unverified.execute_guarded_file_task(
        work_subdir="t1", target_relative_path="out.txt", content_bytes=b"hello"
    )
    assert exec_disabled["status"] == "disabled"

    # 2) 获准隔离测试环境：合法读写通过、路径穿越拦截、超时/超量终止并清理残留
    sandbox_root = tmp_path / "sandbox_mount"
    sandbox_root.mkdir()
    guard = IsolationEnvironmentGuard(
        IsolationConfig(
            os_name="Linux",
            isolation_backend="docker_sandbox",
            isolation_verified_in_env=True,
            allowed_mount_root=sandbox_root,
            allow_network=False,
            max_runtime_seconds=10,
            max_output_bytes=128,
        )
    )
    assert guard.capability_status()["shell_git_exposed"] is True

    ok = guard.execute_guarded_file_task(work_subdir="job-ok", target_relative_path="report.txt", content_bytes=b"ok")
    assert ok["status"] == "completed" and (sandbox_root / "job-ok" / "report.txt").read_bytes() == b"ok"

    escape = guard.execute_guarded_file_task(work_subdir="job-esc", target_relative_path="../../etc/passwd", content_bytes=b"x")
    assert escape["status"] == "denied"

    timeout_res = guard.execute_guarded_file_task(
        work_subdir="job-timeout", target_relative_path="a.txt", content_bytes=b"x", simulated_runtime_seconds=25
    )
    assert timeout_res["status"] == "terminated_timeout" and timeout_res["cleaned_up"] is True
    assert not (sandbox_root / "job-timeout").exists()

    oversize = guard.execute_guarded_file_task(work_subdir="job-big", target_relative_path="big.bin", content_bytes=b"x" * 256)
    assert oversize["status"] == "terminated_resource_limit" and not (sandbox_root / "job-big").exists()
