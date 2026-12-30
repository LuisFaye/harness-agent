"""阶段 4.1 验收测试（D1、D2）：项目隔离、同名资料防串用、只读分享零越权、分支不继承确认与撤权立即生效。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from daily_agent.project_routes import register_project_routes
from daily_agent.project_space import (
    ProjectAccessDeniedError,
    ProjectSpaceStore,
    UNCATEGORIZED_PROJECT_ID,
)


def test_d1_project_rule_isolation_same_title_docs_readonly_share_and_branch_safety(tmp_path: Path):
    """D1：项目甲/乙矛盾规则 + 同名资料互不串用；分享甲会话不授予项目访问权；分支不继承待确认操作。"""
    store = ProjectSpaceStore(root=tmp_path / "projects")
    proj_a = store.create_project(
        owner_user_id="alice",
        name="项目甲",
        rules=["所有金额统一用美元 USD 汇报"],
        allowed_tools=["read_excel"],
    )
    proj_b = store.create_project(
        owner_user_id="alice",
        name="项目乙",
        rules=["所有金额统一用人民币 CNY 汇报"],
        allowed_tools=["query_sql"],
    )

    # 两个项目存在同名资料《结算规则》
    store.ingest_or_update_document(
        proj_a.project_id,
        user_id="alice",
        title="结算规则",
        source="甲/rules.pdf",
        sections=[{"location": "第 1 页", "content": "项目甲结算口径为 USD 税前金额"}],
    )
    store.ingest_or_update_document(
        proj_b.project_id,
        user_id="alice",
        title="结算规则",
        source="乙/rules.pdf",
        sections=[{"location": "第 1 页", "content": "项目乙结算口径为 CNY 含税金额"}],
    )

    # 历史会话默认保留在“未归类”，迁移前可预览权限变化
    assert store.get_session_project_id("sess-legacy", user_id="alice") == UNCATEGORIZED_PROJECT_ID
    preview = store.preview_session_migration(user_id="alice", session_id="sess-legacy", target_project_id=proj_a.project_id)
    assert preview["from_project_id"] == UNCATEGORIZED_PROJECT_ID
    assert "USD" in preview["will_apply_rules"][0]
    store.migrate_session(user_id="alice", session_id="sess-legacy", target_project_id=proj_a.project_id)
    assert store.get_session_project_id("sess-legacy", user_id="alice") == proj_a.project_id

    # 项目甲上下文只含甲的规则与甲的《结算规则》
    ctx_a = store.build_project_context(proj_a.project_id, user_id="alice", query="结算规则金额口径")
    assert ctx_a["rules"] == ["所有金额统一用美元 USD 汇报"]
    assert len(ctx_a["knowledge_hits"]) == 1
    assert "USD" in ctx_a["knowledge_hits"][0]["snippet"]
    assert "CNY" not in ctx_a["knowledge_hits"][0]["snippet"]

    # 项目乙上下文只含乙的规则与乙的《结算规则》
    ctx_b = store.build_project_context(proj_b.project_id, user_id="alice", query="结算规则金额口径")
    assert ctx_b["rules"] == ["所有金额统一用人民币 CNY 汇报"]
    assert len(ctx_b["knowledge_hits"]) == 1
    assert "CNY" in ctx_b["knowledge_hits"][0]["snippet"]

    # 只读分享项目甲会话给 bob：bob 可读快照，但绝不能获得项目甲访问权
    share = store.create_readonly_session_share(
        owner_user_id="alice",
        project_id=proj_a.project_id,
        session_id="sess-legacy",
        messages=[{"role": "user", "content": "查一下结算口径"}, {"role": "assistant", "content": "采用 USD 税前口径"}],
    )
    assert share["grants_project_access"] is False
    snap = store.read_shared_session(share["share_id"])
    assert len(snap["messages"]) == 2
    with pytest.raises(ProjectAccessDeniedError):
        store.get_project(proj_a.project_id, user_id="bob")
    with pytest.raises(ProjectAccessDeniedError):
        store.search_knowledge(proj_a.project_id, user_id="bob", query="结算规则")

    # 会话分支：只继承分叉前消息，绝不继承待确认动作
    branch = store.fork_session_branch(
        user_id="alice",
        project_id=proj_a.project_id,
        source_session_id="sess-legacy",
        messages=[
            {"role": "user", "content": "第 1 条消息"},
            {"role": "assistant", "content": "第 2 条消息"},
            {"role": "user", "content": "分叉后的第 3 条消息"},
        ],
        fork_after_index=1,
        pending_confirmations=[{"confirmation_id": "cfm-danger", "action": "delete_all"}],
    )
    assert len(branch["messages"]) == 2
    assert branch["pending_confirmations"] == []


def test_d2_document_version_update_revocation_deletion_and_top5_hit_accuracy(tmp_path: Path):
    """D2：版本更新原子切换、撤权与删除后立即零命中，并统计带标准来源问题集的 Top-5 命中率。"""
    store = ProjectSpaceStore(root=tmp_path / "projects")
    proj = store.create_project(owner_user_id="alice", name="财务规范库")

    d1 = store.ingest_or_update_document(
        proj.project_id,
        user_id="alice",
        title="差旅报销规范",
        source="finance/travel.pdf",
        sections=[
            {"location": "第 1 页", "content": "差旅住宿标准为一线城市 600 元/晚"},
            {"location": "第 4 页", "content": "国际航班经济舱需提前 7 天审批"},
        ],
    )
    d2 = store.ingest_or_update_document(
        proj.project_id,
        user_id="alice",
        title="采购审批流程",
        source="finance/procurement.pdf",
        sections=[{"location": "第 2 章 2.3 节", "content": "单笔采购超过 5 万元须总监复核"}],
    )

    # 未就绪的新版本不能覆盖当前版本
    still_v1 = store.ingest_or_update_document(
        proj.project_id,
        user_id="alice",
        doc_id=d1.doc_id,
        title="差旅报销规范",
        source="finance/travel.pdf",
        sections=[{"location": "第 1 页", "content": "未就绪草稿"}],
        parse_ready=False,
    )
    assert still_v1.version == 1

    # 就绪后原子升级至 v2
    v2 = store.ingest_or_update_document(
        proj.project_id,
        user_id="alice",
        doc_id=d1.doc_id,
        title="差旅报销规范",
        source="finance/travel.pdf",
        sections=[
            {"location": "第 1 页", "content": "差旅住宿标准调整为一线城市 750 元/晚"},
            {"location": "第 4 页", "content": "国际航班经济舱需提前 7 天审批"},
        ],
        parse_ready=True,
    )
    assert v2.version == 2

    # 带标准来源问题集 Top-5 命中统计
    qa_eval = [
        ("一线城市差旅住宿标准是多少", d1.doc_id, 2, "第 1 页"),
        ("单笔采购超过 5 万元谁来复核", d2.doc_id, 1, "第 2 章 2.3 节"),
    ]
    top5_hits = 0
    for q, expected_doc, expected_ver, expected_loc in qa_eval:
        res = store.search_knowledge(proj.project_id, user_id="alice", query=q, top_k=5)
        if any(h["doc_id"] == expected_doc and h["version"] == expected_ver and h["location"] == expected_loc for h in res):
            top5_hits += 1
    assert top5_hits == 2

    # 通过 API 撤权 d1 -> 立即不再命中；删除 d2 -> 立即不再命中
    app = FastAPI()
    register_project_routes(
        app,
        require_user_dep=lambda: SimpleNamespace(id="alice", username="alice"),
        project_store_factory=lambda: store,
    )
    client = TestClient(app)

    assert client.post(f"/projects/{proj.project_id}/documents/{d1.doc_id}/revoke").status_code == 200
    after_revoke = client.get(f"/projects/{proj.project_id}/search", params={"q": "差旅住宿标准"}).json()
    assert after_revoke["total"] == 0

    assert client.delete(f"/projects/{proj.project_id}/documents/{d2.doc_id}").status_code == 200
    after_delete = client.get(f"/projects/{proj.project_id}/search", params={"q": "采购超过 5 万元"}).json()
    assert after_delete["total"] == 0

    # 经验记忆候选确认后才进入项目上下文
    cand = store.propose_experience_memory(
        proj.project_id,
        user_id="alice",
        task_id="task-99",
        content="月报对比前需先核对元与万元单位换算",
        applicability="所有财务月报对比任务",
        expiry_condition="财务模板改版时复核",
    )
    assert len(store.build_project_context(proj.project_id, user_id="alice", query="月报")["confirmed_experience_memories"]) == 0
    assert client.post(f"/projects/{proj.project_id}/experience/{cand.candidate_id}", json={"approved": True}).status_code == 200
    assert len(store.build_project_context(proj.project_id, user_id="alice", query="月报")["confirmed_experience_memories"]) == 1
