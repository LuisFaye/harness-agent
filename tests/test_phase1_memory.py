"""阶段 1.1（S5）验收测试：记忆作用域、限时覆盖、相关性召回、暂停/删除与跨用户隔离（A1、A2、A7）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient

from daily_agent.api import create_app
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.auth_service import SESSION_COOKIE_NAME
from daily_agent.context import MySQLContextBuilder
from daily_agent.memory_extractor import (
    RuleBasedMemoryExtractor,
    persist_extracted_memories,
)
from daily_agent.memory_models import MemoryRecord, Preference
from daily_agent.memory_retrieval import select_relevant_memories, select_relevant_memory_matches
from daily_agent.memory_scopes import MemoryScopeStore, SCOPE_TASK, SCOPE_TIMED, SCOPE_TURN, SCOPE_USER
from daily_agent.services.memory_management_service import MemoryManagementService


class _InMemoryStore:
    """隔离内存存储，模拟 MySQLMemoryStore 的偏好、事实与历史接口。"""

    def __init__(self) -> None:
        self.preferences: dict[tuple[str, str], str] = {}
        self.memories: list[tuple[str, MemoryRecord]] = []
        self._next_id = 1
        self.summaries: dict[tuple[str, str], str] = {}

    def set_preference(self, key: str, value: str, user_id: str) -> None:
        self.preferences[(user_id, key)] = value

    def delete_preference(self, key: str, user_id: str) -> bool:
        return self.preferences.pop((user_id, key), None) is not None

    def list_preferences(self, user_id: str) -> list[Preference]:
        return [
            Preference(key=k, value=v)
            for (uid, k), v in sorted(self.preferences.items())
            if uid == user_id
        ]

    def add_memory(self, text: str, user_id: str, source: str = "auto", expires_at=None) -> MemoryRecord:
        rec = MemoryRecord(
            id=self._next_id,
            memory_text=text,
            source=source,
            created_at=datetime.now(timezone.utc),
            expires_at=expires_at,
        )
        self._next_id += 1
        self.memories.insert(0, (user_id, rec))
        return rec

    def list_memories(self, user_id: str, limit: int = 200) -> list[MemoryRecord]:
        return [rec for uid, rec in self.memories if uid == user_id][:limit]

    def recent_memories(self, user_id: str, limit: int = 5) -> list[str]:
        return [rec.memory_text for rec in self.list_memories(user_id, limit=limit)]

    def delete_memory(self, memory_id: int, user_id: str) -> bool:
        before = len(self.memories)
        self.memories = [(uid, rec) for uid, rec in self.memories if not (uid == user_id and rec.id == memory_id)]
        return len(self.memories) < before

    def list_conversation_messages(self, user_id: str, session_id: str, limit=None):
        return []

    def get_conversation_summary(self, user_id: str, session_id: str):
        text = self.summaries.get((user_id, session_id))
        if not text:
            return None
        return SimpleNamespace(summary_text=text, summarized_message_count=2)


# ---------------------------------------------------------------------------
# A1: 临时偏好仅本轮生效不污染下次；限时覆盖 3 天内生效，推进时钟到期恢复中文默认
# ---------------------------------------------------------------------------


def test_a1_temporary_preference_and_timed_3day_override_lifecycle(tmp_path):
    store = _InMemoryStore()
    scope_store = MemoryScopeStore(root=tmp_path / "scopes")
    t0 = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)

    # 1) 默认中文长期偏好
    persist_extracted_memories("以后默认用中文回答", user_id="u1", store=store, scope_store=scope_store, now=t0)
    assert store.preferences[("u1", "response_language")] == "中文"

    # 2) “这次用英文回答，下次还是中文” -> 仅本轮生效（turn），绝不改写长期偏好
    extracted_temp = persist_extracted_memories(
        "这次用英文回答，下次还是中文",
        user_id="u1",
        store=store,
        scope_store=scope_store,
        now=t0,
    )
    assert any(item.key == "response_language" and item.value == "英文" and item.scope == SCOPE_TURN for item in extracted_temp)
    assert store.preferences[("u1", "response_language")] == "中文"

    # 本轮带上 turn_overrides -> 本次英文；新会话不带 -> 下次恢复中文
    builder = MySQLContextBuilder(store=store, scope_store=scope_store)
    this_turn = builder.build_prompt_message_context(
        user_id="u1",
        session_id="s1",
        query="介绍一下索引",
        turn_overrides=(("response_language", "英文"),),
        now=t0,
    )
    next_session = builder.build_prompt_message_context(
        user_id="u1",
        session_id="s2",
        query="介绍一下索引",
        now=t0,
    )
    assert "英文" in this_turn.session_context
    assert "中文" in next_session.session_context
    assert "英文" not in next_session.session_context

    # 3) “记住 3 天，用英文回答” -> timed 覆盖，3 天内生效，推进时钟 +4 天自动恢复中文默认
    extracted_timed = persist_extracted_memories(
        "记住 3 天，用英文回答",
        user_id="u1",
        store=store,
        scope_store=scope_store,
        now=t0,
    )
    assert any(
        item.key == "response_language"
        and item.value == "英文"
        and item.scope == SCOPE_TIMED
        and item.expires_at is not None
        for item in extracted_timed
    )
    assert store.preferences[("u1", "response_language")] == "中文"  # 长期默认值保持不变

    within_ttl = builder.build_prompt_message_context(
        user_id="u1",
        session_id="s3",
        query="请说明发布流程",
        now=t0 + timedelta(days=2),
    )
    after_ttl = builder.build_prompt_message_context(
        user_id="u1",
        session_id="s4",
        query="请说明发布流程",
        now=t0 + timedelta(days=4),
    )
    assert "英文" in within_ttl.session_context
    assert "中文" in after_ttl.session_context
    assert "英文" not in after_ttl.session_context


# ---------------------------------------------------------------------------
# A2: 10 条无关记录后主流程仍通过相关性召回旧事实，删除后新会话不再引用，跨用户隔离
# ---------------------------------------------------------------------------


def test_a2_main_pipeline_relevance_recall_deletion_and_cross_user_isolation(tmp_path):
    store = _InMemoryStore()
    scope_store = MemoryScopeStore(root=tmp_path / "scopes")
    builder = MySQLContextBuilder(store=store, scope_store=scope_store)

    # 写入目标旧事实
    target = store.add_memory("我们的财务月报统一采用华东与华北双区口径", user_id="u1", source="manual")
    # 随后写入 10 条完全无关的较新记录（旧实现 recent_memories(5) 会彻底挤掉旧事实！）
    for idx in range(10):
        store.add_memory(f"无关测试笔记编号 {idx}：今天午饭吃了拉面", user_id="u1", source="auto")

    ctx = builder.build_prompt_message_context(
        user_id="u1",
        session_id="s-new",
        query="财务月报按什么口径统计？",
    )
    assert "华东与华北双区口径" in ctx.volatile_context
    assert any("华东与华北双区口径" in str(m.get("text") or "") for m in ctx.adopted_memories)

    # 另一用户始终不可见
    other_ctx = builder.build_prompt_message_context(
        user_id="u2",
        session_id="s-other",
        query="财务月报按什么口径统计？",
    )
    assert "华东与华北双区口径" not in other_ctx.volatile_context

    # 删除后新会话不再引用，且即便旧摘要包含该文本也会被抑制
    mgmt = MemoryManagementService(store_factory=lambda: store, scope_store=scope_store)
    assert mgmt.delete_memory(user_id="u1", memory_id=f"mysql-mem:{target.id}") is True
    store.summaries[("u1", "s-after-del")] = "旧摘要：我们的财务月报统一采用华东与华北双区口径"

    after_del = builder.build_prompt_message_context(
        user_id="u1",
        session_id="s-after-del",
        query="财务月报按什么口径统计？",
    )
    assert "华东与华北双区口径" not in after_del.volatile_context


# ---------------------------------------------------------------------------
# A7: 临时、长期、冲突、过期、无相关事实五类输入与管理 API 暂停/编辑/删除验证
# ---------------------------------------------------------------------------


def test_a7_five_memory_categories_and_management_api(tmp_path):
    extractor = RuleBasedMemoryExtractor()
    t0 = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)

    # 任务级约束不升级为全局长期偏好
    task_items = extractor.extract("这个任务用英文回答", now=t0)
    assert task_items and task_items[0].scope == SCOPE_TASK

    # 过期与无相关事实过滤
    expired_rec = MemoryRecord(
        id=1,
        memory_text="过期的部署窗口是上周五",
        source="auto",
        expires_at=t0 - timedelta(hours=1),
    )
    valid_rec = MemoryRecord(
        id=2,
        memory_text="生产发布窗口是每周二晚十点",
        source="manual",
        expires_at=t0 + timedelta(days=30),
    )
    assert select_relevant_memories("部署窗口是什么时候？", [expired_rec, valid_rec], now=t0) == [
        "生产发布窗口是每周二晚十点"
    ]
    assert select_relevant_memory_matches("帮我画一只猫", [valid_rec], now=t0) == []

    # /memories HTTP 管理接口：创建、筛选、编辑、暂停、恢复、删除、跨用户隔离
    store = _InMemoryStore()
    scope_store = MemoryScopeStore(root=tmp_path / "api_scopes")
    mgmt = MemoryManagementService(store_factory=lambda: store, scope_store=scope_store)
    users = {
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
        "tok-u2": AuthenticatedUser(id="u2", email="u2@example.com", display_name="U2", role="member", status="active"),
    }
    auth_stub = SimpleNamespace(store=SimpleNamespace(), init_schema=lambda: None, authenticate=lambda tok: users.get(tok))
    app = create_app(auth_service=auth_stub, memory_management_service=mgmt)
    client = TestClient(app)
    h1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}
    h2 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u2"}

    # 未登录拒绝
    assert client.get("/memories").status_code == 401

    # 创建限时偏好覆盖与长期事实
    c1 = client.post(
        "/memories",
        json={"kind": "preference", "scope": "timed", "key": "response_language", "value": "英文", "expires_in_days": 3},
        headers=h1,
    )
    assert c1.status_code == 200
    mem_id = c1.json()["item"]["id"]
    assert c1.json()["item"]["scope"] == "timed"

    # 列表与按作用域筛选；u2 看不到 u1 的记忆
    listed = client.get("/memories", params={"scope": "timed"}, headers=h1)
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1
    assert "不会删除历史聊天原文" in listed.json()["notice"]
    assert client.get("/memories", headers=h2).json()["items"] == []

    # 暂停 -> 生效查询排除；恢复 -> 重新生效
    paused = client.post(f"/memories/{mem_id}/pause", headers=h1)
    assert paused.status_code == 200 and paused.json()["item"]["paused"] is True
    assert scope_store.list_entries("u1", include_paused=False) == []

    resumed = client.post(f"/memories/{mem_id}/resume", headers=h1)
    assert resumed.status_code == 200 and resumed.json()["item"]["paused"] is False

    # 编辑与删除
    edited = client.patch(f"/memories/{mem_id}", json={"value": "中文"}, headers=h1)
    assert edited.status_code == 200 and edited.json()["item"]["value"] == "中文"

    # u2 尝试删除 u1 记忆返回 404
    assert client.delete(f"/memories/{mem_id}", headers=h2).status_code == 404
    assert client.delete(f"/memories/{mem_id}", headers=h1).status_code == 200
    assert client.get("/memories", headers=h1).json()["items"] == []
