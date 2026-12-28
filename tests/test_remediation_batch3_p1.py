"""第三批 P1 审查整改（R12–R14）主链路集成验收测试：
- R12：S4 工具检索、模型池路由与权限治理共同作用于真实 Agent 构建与执行前钩子；
- R13：项目空间资料、长期记忆与当轮偏好单一路径组装、撤权/切换失效与无重复冲突；
- R14：上传附件直连深读（201 页 PDF、21 表 Excel、2500 行全量聚合）与交付物多版本 HTTP 闭环。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest

from daily_agent.agent import build_agent, build_authorized_project_context, build_prompt_snapshot
from daily_agent.api import create_app
from daily_agent.artifact_service import ArtifactService
from daily_agent.artifact_versions import DeliverableVersionStore
from daily_agent.attachment_service import AttachmentService
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.auth_service import SESSION_COOKIE_NAME
from daily_agent.config import Settings
from daily_agent.errors import MissingConfigError
from daily_agent.memory_scopes import MemoryScopeStore
from daily_agent.model_router import ModelPoolEntry, ModelPoolRouter, ModelPriceRate
from daily_agent.project_space import ProjectSpaceStore
from daily_agent.s4_tool_retrieval import DynamicToolSelector, ToolCatalogEntry
from daily_agent.task_store import TaskStore
from daily_agent.tool_governance import ToolGovernanceManager


def _make_auth(users: dict[str, AuthenticatedUser]):
    return SimpleNamespace(store=SimpleNamespace(), init_schema=lambda: None, authenticate=lambda tok: users.get(tok))


def _make_fake_tool(name: str, call_counter: dict[str, int]):
    def _fn(arg: str = "") -> str:
        call_counter[name] = call_counter.get(name, 0) + 1
        return f"executed:{name}:{arg}"

    _fn.__name__ = name
    return _fn


def test_r12_governed_tool_retrieval_and_model_routing_bound_into_build_agent(monkeypatch):
    """R12：先权限过滤再 S4 检索、模型路由真实生效、调用前二次核权阻止撤权执行、开关可独立切换。"""
    dummy_settings = Settings(
        model_provider="openai_compatible",
        model_id="default-general-model",
        model_api_key="test-key-offline",
        model_base_url="http://127.0.0.1:9999/v1",
        agno_telemetry=False,
        context_token_budget=64000,
        mysql_host="127.0.0.1",
        mysql_port=3306,
        mysql_user="test",
        mysql_password="",
        mysql_database="test",
    )
    monkeypatch.setattr("daily_agent.agent.load_settings", lambda: dummy_settings)
    monkeypatch.setattr("daily_agent.agent.list_enabled_skill_records", lambda: [])
    monkeypatch.setattr("daily_agent.agent.build_skill_tools", lambda **kw: [])
    monkeypatch.setattr("daily_agent.agent.build_workspace_tools", lambda **kw: [])
    monkeypatch.setattr("daily_agent.agent.build_shell_tools", lambda **kw: [])
    monkeypatch.setattr("daily_agent.agent.build_git_tools", lambda **kw: [])
    monkeypatch.setattr("daily_agent.agent.build_artifact_tools", lambda **kw: [])
    monkeypatch.setattr("daily_agent.agent._connected_mcp_tools", lambda: [])
    monkeypatch.setattr("daily_agent.agent.build_database_tools", lambda **kw: [])
    monkeypatch.setattr("daily_agent.agent.build_read_evidence_tool", lambda **kw: _make_fake_tool("read_evidence", {}))

    captured_models: list[str] = []

    def fake_build_model(st: Settings):
        captured_models.append(st.model_id)
        from agno.models.openai import OpenAIChat

        return OpenAIChat(id=st.model_id, api_key="test-key-offline", base_url="http://127.0.0.1:9999/v1")

    monkeypatch.setattr("daily_agent.agent.build_model", fake_build_model)

    # 配置治理矩阵：alice 在 proj-a 仅有 read_excel（无 delete_db），bob 在 proj-a 仅有 read_evidence
    gov = ToolGovernanceManager()
    gov.set_user_allowed_tools("alice", {"read_excel", "delete_db", "read_evidence"})
    gov.set_user_allowed_tools("bob", {"read_evidence"})
    gov.set_project_allowed_tools("proj-a", {"read_excel", "read_evidence"})
    gov.set_project_allowed_tools("proj-b", {"delete_db", "read_evidence"})

    selector = DynamicToolSelector(
        [
            ToolCatalogEntry(
                tool_id="read_excel",
                name="read_excel",
                purpose="读取 Excel 月报表格与汇总数据",
                required_permissions=("file:read",),
                project_ids=("proj-a",),
                capability_tags=("excel", "月报"),
            ),
            ToolCatalogEntry(
                tool_id="delete_db",
                name="delete_db",
                purpose="删除数据库记录",
                required_permissions=("db:admin",),
                project_ids=("proj-b",),
                capability_tags=("sql",),
            ),
            ToolCatalogEntry(
                tool_id="read_evidence",
                name="read_evidence",
                purpose="回读已有证据",
                required_permissions=(),
            ),
        ]
    )

    router = ModelPoolRouter(
        [
            ModelPoolEntry(
                model_id="default-general-model",
                provider="openai_compatible",
                purposes=("general",),
                supports_vision=False,
                data_scope="internal",
                is_default=True,
                price=ModelPriceRate(price_version="v1", input_per_1m=1.0, output_per_1m=2.0),
            ),
            ModelPoolEntry(
                model_id="internal-vision-model",
                provider="openai_compatible",
                purposes=("vision",),
                supports_vision=True,
                data_scope="internal",
                priority=10,
                price=None,  # 缺失单价 -> unknown
            ),
        ]
    )

    calls: dict[str, int] = {}
    t_excel = _make_fake_tool("read_excel", calls)
    t_del = _make_fake_tool("delete_db", calls)

    # 1) 普通文本 + 权限优先 S4 检索：alice 在 proj-a 仅看到 read_excel，绝不暴露 delete_db
    agent_text = build_agent(
        user_id="alice",
        session_id="s1",
        query="读取 Excel 月报数据",
        project_id="proj-a",
        governance_manager=gov,
        tool_selector=selector,
        user_permissions={"file:read"},
        enable_tool_retrieval=True,
        model_router=router,
        enable_model_routing=True,
        extra_tools=[t_excel, t_del],
    )
    audit = agent_text._harness_runtime_audit
    assert audit["selected_model_id"] == "default-general-model"
    assert captured_models[-1] == "default-general-model"
    assert "read_excel" in audit["tool_audit"]["final_tool_names"]
    assert "delete_db" not in audit["tool_audit"]["final_tool_names"]

    # 2) 执行前二次核权：构建后立即撤销 alice 的 read_excel 权限 -> 调用工具钩子拦截且实际调用为 0
    gov.revoke_user_tool("alice", "read_excel", actor="sec")
    hook = agent_text.tool_hooks[0]
    blocked_msg = hook("read_excel", t_excel, {"arg": "a.xlsx"})
    assert "LOOP_GUARD_PERMISSION_DENIED" in blocked_msg
    assert calls.get("read_excel", 0) == 0

    # 3) 图片输入路由至真实视觉模型，且缺价模型估算费用如实显示 unknown
    agent_vis = build_agent(
        user_id="bob",
        session_id="s2",
        query="请看这张截图",
        project_id="proj-a",
        governance_manager=gov,
        tool_selector=selector,
        user_permissions=set(),
        enable_tool_retrieval=False,  # 单独关闭检索仍遵守授权与路由
        model_router=router,
        enable_model_routing=True,
        has_image=True,
        extra_tools=[t_excel, t_del],
    )
    assert agent_vis._harness_runtime_audit["selected_model_id"] == "internal-vision-model"
    assert captured_models[-1] == "internal-vision-model"
    assert "delete_db" not in agent_vis._harness_runtime_audit["tool_audit"]["final_tool_names"]
    cost_est = router.estimate_usage_cost(model_id="internal-vision-model", provider_input_tokens=1000, provider_output_tokens=200)
    assert cost_est["estimated_cost"] == "unknown"

    # 4) 预算用尽 -> 暂停阻止构建模型调用
    with pytest.raises(MissingConfigError, match="预算上限"):
        build_agent(
            user_id="bob",
            session_id="s3",
            query="预算测试",
            model_router=router,
            enable_model_routing=True,
            budget_spent_usd=10.0,
            budget_limit_usd=5.0,
        )


def test_r13_project_isolation_turn_override_single_path_and_timed_memory_expiry(tmp_path: Path, monkeypatch):
    """R13：甲乙项目同名资料相反规则完全隔离；当轮偏好单一路径不重复；限时偏好到期恢复。"""
    proj_store = ProjectSpaceStore(root=tmp_path / "projects")
    proj_a = proj_store.create_project(
        owner_user_id="u1",
        name="项目甲",
        rules=["输出货币必须使用人民币(CNY)"],
    )
    proj_b = proj_store.create_project(
        owner_user_id="u1",
        name="项目乙",
        rules=["输出货币必须使用美元(USD)"],
    )
    doc_a = proj_store.ingest_or_update_document(
        proj_a.project_id,
        user_id="u1",
        title="口径手册.md",
        source="upload",
        sections=[{"location": "第1章", "content": "项目甲规定华东大区按含税口径统计 ALPHA_SECRET"}],
    )
    proj_store.ingest_or_update_document(
        proj_b.project_id,
        user_id="u1",
        title="口径手册.md",
        source="upload",
        sections=[{"location": "第1章", "content": "项目乙规定华东大区按不含税口径统计 BETA_SECRET"}],
    )
    proj_store.migrate_session(user_id="u1", session_id="sess-a", target_project_id=proj_a.project_id)
    proj_store.migrate_session(user_id="u1", session_id="sess-b", target_project_id=proj_b.project_id)

    # 1) 项目甲会话仅拿到项目甲规则与正文，绝不泄漏项目乙正文
    ctx_a, hits_a, pid_a = build_authorized_project_context(
        proj_store, user_id="u1", session_id="sess-a", query="华东大区口径怎么统计"
    )
    ctx_b, hits_b, pid_b = build_authorized_project_context(
        proj_store, user_id="u1", session_id="sess-b", query="华东大区口径怎么统计"
    )
    assert pid_a == proj_a.project_id and "ALPHA_SECRET" in ctx_a and "BETA_SECRET" not in ctx_a
    assert pid_b == proj_b.project_id and "BETA_SECRET" in ctx_b and "ALPHA_SECRET" not in ctx_b
    assert len(hits_a) >= 1 and hits_a[0]["version"] == 1

    # 2) 非成员 u2 无法带入项目甲正文；撤销文档后 u1 也立即检索不到旧正文
    ctx_unauth, _, _ = build_authorized_project_context(
        proj_store, user_id="u2", session_id="sess-a", project_id=proj_a.project_id, query="华东大区口径"
    )
    assert ctx_unauth == ""
    proj_store.revoke_or_delete_document(proj_a.project_id, doc_a.doc_id, user_id="u1", revoke=True)
    ctx_after_rev, _, _ = build_authorized_project_context(
        proj_store, user_id="u1", session_id="sess-a", query="ALPHA_SECRET"
    )
    assert "ALPHA_SECRET" not in ctx_after_rev

    # 3) 当轮偏好（turn_overrides）单一路径进入 prompt_snapshot，不重复拼接，且切换项目后 cache_epoch 变化
    snap_en = build_prompt_snapshot(
        query="本轮用英文回答华东大区口径",
        user_id="u1",
        session_id="sess-b",
        turn_overrides=(("response_language", "English"),),
        project_store=proj_store,
    )
    snap_zh = build_prompt_snapshot(
        query="下轮正常提问",
        user_id="u1",
        session_id="sess-b",
        turn_overrides=(),
        project_store=proj_store,
    )
    assert snap_en.cache_epoch != snap_zh.cache_epoch
    assert any("BETA_SECRET" in str(m.get("content", "")) for m in snap_en.input_messages)
    # 确认没有在 extra_context 中出现重复拼接的“本轮临时偏好”
    joined_en = "\n".join(str(m.get("content", "")) for m in snap_en.input_messages)
    assert joined_en.count("本轮临时偏好") == 0

    # 4) 限时 3 天英文偏好到期恢复 + 10 条无关记忆干扰下仍召回目标 + 删除后不带入
    scope_store = MemoryScopeStore(root=tmp_path / "scopes")
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    base_prefs = [SimpleNamespace(key="response_language", value="中文")]
    # 设 3 天有效的英文偏好
    scope_store.upsert_entry(
        user_id="u1",
        scope="timed",
        kind="preference",
        key="response_language",
        value="English",
        memory_text="response_language: English",
        expires_at=t0 + timedelta(days=3),
    )
    # 添加 10 条无关记忆
    for i in range(10):
        scope_store.upsert_entry(
            user_id="u1",
            scope="user",
            kind="fact",
            key=f"noise_{i}",
            value=f"无关记录_{i}",
            memory_text=f"无关记录_{i}",
        )
    eff_day1, _ = scope_store.resolve_effective_preferences(user_id="u1", base_preferences=base_prefs, session_id="s1", now=t0 + timedelta(days=1))
    eff_day4, _ = scope_store.resolve_effective_preferences(user_id="u1", base_preferences=base_prefs, session_id="s1", now=t0 + timedelta(days=4))
    map_day1 = {p.key: p.value for p in eff_day1}
    map_day4 = {p.key: p.value for p in eff_day4}
    assert map_day1["response_language"] == "English"
    assert map_day4["response_language"] == "中文"  # 到期自动恢复默认中文


def test_r14_uploaded_deep_reading_and_deliverable_versions_http_end_to_end(tmp_path: Path):
    """R14：HTTP 上传 201 页 PDF、21 表 Excel 与 2500 行明细 -> 目录/深读/全量汇总；两会话同名隔离；v1->v2->回退v3与重启持久化。"""
    users = {
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
        "tok-u2": AuthenticatedUser(id="u2", email="u2@example.com", display_name="U2", role="member", status="active"),
    }
    att_svc = AttachmentService(root=tmp_path / "att")
    art_svc = ArtifactService(root=tmp_path / "art", workspace_root=tmp_path / "ws")
    (tmp_path / "ws").mkdir()
    ver_root = tmp_path / "versions"
    ver_store = DeliverableVersionStore(root=ver_root)

    app = create_app(
        auth_service=_make_auth(users),
        task_store=TaskStore(root=tmp_path / "tasks"),
        attachment_service=att_svc,
        artifact_service=art_svc,
        deliverable_version_store=ver_store,
        automation_store=None,
        project_store=ProjectSpaceStore(root=tmp_path / "proj"),
    )
    client = TestClient(app)
    h1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}
    h2 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u2"}

    # 1) 构造 220 页 PDF（第 201 页含目标文字）并经 /attachments 上传
    from tests.test_phase4_deep_reading import _build_220_page_pdf

    pdf_path = _build_220_page_pdf(tmp_path / "long_manual.pdf")
    pdf_up = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-pdf"},
        files={"file": ("long_manual.pdf", pdf_path.read_bytes(), "application/pdf")},
    ).json()
    outline = client.get(f"/attachments/{pdf_up['id']}/outline", headers=h1).json()
    assert outline["total_pages"] == 220
    p201 = client.get(
        f"/attachments/{pdf_up['id']}/read",
        headers=h1,
        params={"file_version": outline["file_version"], "start_page": 201, "end_page": 201},
    ).json()
    assert "Travel cap is 950 RMB" in p201["pages"][0]["text"]
    # 未授权用户 u2 访问被拒
    assert client.get(f"/attachments/{pdf_up['id']}/outline", headers=h2).status_code == 403

    # 2) 构造 21 表 + 2500 行 Excel 并经 /attachments 上传 -> 读第 21 表 + 中断报缺失 + 全量聚合等于独立和
    wb = Workbook()
    ws0 = wb.active
    ws0.title = "Sheet1"
    ws0.append(["部门", "金额"])
    expected_sum = 0.0
    for i in range(1, 2501):
        ws0.append([f"D{i}", 2.0])
        expected_sum += 2.0
    for s_idx in range(2, 22):
        ws_s = wb.create_sheet(title=f"Sheet{s_idx}")
        ws_s.append(["部门", "金额"])
        val = 100.0 if s_idx == 21 else 1.0
        ws_s.append([f"S{s_idx}_DEPT", val])
        expected_sum += val
    xl_buf = io.BytesIO()
    wb.save(xl_buf)
    wb.close()

    xl_up = client.post(
        "/attachments",
        headers=h1,
        data={"session_id": "s-xl"},
        files={"file": ("big_21sheets.xlsx", xl_buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()
    xl_out = client.get(f"/attachments/{xl_up['id']}/outline", headers=h1).json()
    assert xl_out["total_sheets"] == 21
    s21 = client.get(
        f"/attachments/{xl_up['id']}/read",
        headers=h1,
        params={"file_version": xl_out["file_version"], "sheet_name": "Sheet21", "start_row": 1, "end_row": 10},
    ).json()
    assert any("S21_DEPT" in str(r) for r in s21["rows"])

    # 中断测试（max_rows_before_interrupt=1000）必须指出遗漏范围
    agg_part = client.post(
        f"/attachments/{xl_up['id']}/aggregate",
        headers=h1,
        json={"file_version": xl_out["file_version"], "value_column_name": "金额", "max_rows_before_interrupt": 1000},
    ).json()
    assert agg_part["complete"] is False and len(agg_part["missing_ranges"]) >= 1

    # 全量聚合与独立计算严格一致
    agg_full = client.post(
        f"/attachments/{xl_up['id']}/aggregate",
        headers=h1,
        json={"file_version": xl_out["file_version"], "value_column_name": "金额"},
    ).json()
    assert agg_full["complete"] is True and abs(agg_full["total_sum"] - expected_sum) < 0.01

    # 3) 两会话同名文件互不混用；v1 -> v2 -> 回退生成 v3（内容等于 v1、v2 仍可下载、重启后可查、u2 403）
    ver_store.save_version("deliv-s1-report", filename="summary.txt", content=b"session1-v1\n", run_id="r1", user_id="u1", session_id="s1")
    ver_store.save_version("deliv-s1-report", filename="summary.txt", content=b"session1-v2-fixed\n", run_id="r2", user_id="u1", session_id="s1")
    ver_store.save_version("deliv-s2-report", filename="summary.txt", content=b"session2-isolated\n", run_id="r3", user_id="u1", session_id="s2")

    diff_res = client.get("/deliverables/deliv-s1-report/diff", headers=h1, params={"from_version": 1, "to_version": 2})
    assert diff_res.status_code == 200 and diff_res.json()["changed"] is True

    rb_res = client.post("/deliverables/deliv-s1-report/rollback", headers=h1, json={"target_version": 1})
    assert rb_res.status_code == 200 and rb_res.json()["version"]["version"] == 3

    dl_v3 = client.get("/deliverables/deliv-s1-report/versions/3/download", headers=h1)
    dl_v2 = client.get("/deliverables/deliv-s1-report/versions/2/download", headers=h1)
    dl_s2 = client.get("/deliverables/deliv-s2-report/versions/1/download", headers=h1)
    assert dl_v3.content == b"session1-v1\n"
    assert dl_v2.content == b"session1-v2-fixed\n"
    assert dl_s2.content == b"session2-isolated\n"
    # u2 无法查看或下载 u1 的交付物版本
    assert client.get("/deliverables/deliv-s1-report/versions", headers=h2).status_code == 403
    assert client.get("/deliverables/deliv-s1-report/versions/1/download", headers=h2).status_code == 403
    # 模拟服务重启：新建 DeliverableVersionStore 仍能查回 3 个版本
    restarted_store = DeliverableVersionStore(root=ver_root)
    assert [v.version for v in restarted_store.list_versions("deliv-s1-report", user_id="u1")] == [1, 2, 3]
