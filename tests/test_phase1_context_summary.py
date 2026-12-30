"""阶段 1.2（S2）验收测试：结构化摘要、约束撤销、增量游标边界与失败保底恢复（A3）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from daily_agent.context import MySQLContextBuilder
from daily_agent.conversation_summary import (
    compress_conversation_history,
    parse_structured_summary,
    visible_summary_lines,
)
from daily_agent.memory import MySQLMemoryStore
from daily_agent.memory_models import ConversationMessage, ConversationSummary


class _IncrementalMemoryStore:
    """支持 (created_at, id) 复合游标与查询行数统计的内存历史存储，复用 MySQLMemoryStore.refresh_conversation_summary。"""

    def __init__(self) -> None:
        self.messages: list[ConversationMessage] = []
        self.summary: ConversationSummary | None = None
        self.full_scans = 0
        self.incremental_scans = 0
        self.last_queried_rows = 0
        self._next_id = 1

    def append(self, role: str, content: str, *, created_at: datetime) -> ConversationMessage:
        msg = ConversationMessage(
            id=self._next_id,
            session_id="s-a3",
            role=role,
            content=content,
            created_at=created_at,
        )
        self._next_id += 1
        self.messages.append(msg)
        return msg

    def list_preferences(self, user_id: str):
        return []

    def list_memories(self, user_id: str, limit: int = 200):
        return []

    def recent_memories(self, user_id: str, limit: int = 5):
        return []

    def list_conversation_messages(self, user_id: str, session_id: str, limit: int | None = None):
        self.full_scans += 1
        ordered = sorted(self.messages, key=lambda m: (m.created_at, m.id), reverse=True)
        res = ordered[:limit] if limit is not None else ordered
        self.last_queried_rows = len(res)
        return res

    def list_conversation_messages_after(
        self,
        *,
        user_id: str,
        session_id: str,
        after_created_at: datetime | str,
        after_id: int,
        limit: int | None = None,
    ):
        self.incremental_scans += 1
        cursor_ts = (
            after_created_at
            if isinstance(after_created_at, datetime)
            else datetime.fromisoformat(str(after_created_at).replace("Z", "+00:00"))
        )
        ordered = sorted(self.messages, key=lambda m: (m.created_at, m.id))
        res = [
            m
            for m in ordered
            if (m.created_at > cursor_ts) or (m.created_at == cursor_ts and m.id > int(after_id))
        ]
        if limit is not None:
            res = res[:limit]
        self.last_queried_rows = len(res)
        return res

    def _cursor_message_exists(self, *, user_id: str, session_id: str, message_id: int) -> bool:
        return any(m.id == int(message_id) for m in self.messages)

    def get_conversation_summary(self, user_id: str, session_id: str):
        return self.summary

    def save_conversation_summary(self, user_id: str, session_id: str, summary_text: str, summarized_message_count: int):
        self.summary = ConversationSummary(
            user_id=user_id,
            session_id=session_id,
            summary_text=summary_text,
            summarized_message_count=summarized_message_count,
            updated_at=datetime.now(timezone.utc),
        )
        return self.summary

    def delete_conversation_summary(self, user_id: str, session_id: str):
        self.summary = None
        return True

    def refresh(self, **kwargs):
        return MySQLMemoryStore.refresh_conversation_summary(self, **kwargs)


def test_a3_two_constraints_revoke_one_two_compactions_incremental_cursor_and_failure_recovery():
    """A3：首轮设两条约束，中途撤销一条，强制触发两次摘要并追加新轮次；验证增量查询与摘要失败保底。"""
    store = _IncrementalMemoryStore()
    t0 = datetime(2026, 12, 26, 9, 0, 0, tzinfo=timezone.utc)

    # 同一时间戳多条消息，验证 (created_at, id) 复合游标不重不漏
    store.append("user", "对比 oct.xlsx 和 nov.xlsx 两份月报。只算华东区；回答控制在 50 字以内。", created_at=t0)
    store.append("assistant", "已确认口径：只算华东区且控制在 50 字以内。已读取 oct.xlsx（证据 ev-001）。", created_at=t0)
    store.append("user", "继续读取 nov.xlsx。", created_at=t0 + timedelta(seconds=10))
    store.append("assistant", "已完成 nov.xlsx 读取（证据 ev-002）。", created_at=t0 + timedelta(seconds=10))
    store.append("user", "先确认一下当前进度。", created_at=t0 + timedelta(seconds=20))
    store.append("assistant", "当前两份月报都已读取，准备计算差额。", created_at=t0 + timedelta(seconds=20))

    # 第一次强制摘要（keep_messages=1 轮 = 保留最后 2 条）
    s1 = store.refresh(user_id="u1", session_id="s-a3", keep_messages=1, token_threshold=20)
    assert s1 is not None
    p1 = parse_structured_summary(s1.summary_text)
    assert p1 is not None
    assert p1.last_message_id == 4
    assert any("华东区" in c for c in p1.active_constraints)
    assert any("50 字" in c for c in p1.active_constraints)
    assert "oct.xlsx" in p1.related_files and "nov.xlsx" in p1.related_files

    # 中途撤销“50 字以内”约束，同时新增两条对话
    store.append("user", "取消 50 字以内的字数限制，可以详细展开说明。", created_at=t0 + timedelta(seconds=30))
    store.append("assistant", "好的，已取消字数限制，仍保留只算华东区口径。", created_at=t0 + timedelta(seconds=30))
    store.append("user", "开始汇总差额并输出 Excel。", created_at=t0 + timedelta(seconds=40))
    store.append("assistant", "已生成 diff_east.xlsx（证据 ev-003）。", created_at=t0 + timedelta(seconds=40))

    # 模拟一次摘要失败 -> 必须保留旧摘要版本和旧游标（last_message_id 仍为 4）
    full_scans_before_fail = store.full_scans

    def _broken_summarizer(*args, **kwargs):
        raise RuntimeError("simulated summarizer outage")

    after_fail = store.refresh(
        user_id="u1",
        session_id="s-a3",
        keep_messages=1,
        token_threshold=20,
        summarizer=_broken_summarizer,
    )
    assert after_fail is not None
    assert parse_structured_summary(after_fail.summary_text).last_message_id == 4
    assert store.full_scans == full_scans_before_fail  # 走增量游标，没有全量扫描！

    # 第二次正常强制摘要 -> 走增量游标合并，仅剩“华东区”有效约束，已撤销的“50 字”转入 rejected_options
    s2 = store.refresh(user_id="u1", session_id="s-a3", keep_messages=1, token_threshold=20)
    assert s2 is not None
    p2 = parse_structured_summary(s2.summary_text)
    assert p2 is not None
    assert p2.last_message_id == 8
    assert any("华东区" in c for c in p2.active_constraints)
    assert all("50 字" not in c for c in p2.active_constraints)
    assert any("50 字" in r for r in p2.rejected_options)
    assert store.full_scans == full_scans_before_fail  # 仍未全量扫描！

    # 追加新轮次后构建 Prompt 上下文：只查游标之后的消息（id 9, 10, 11 -> 3 行，而非全量 11 行）
    store.append("user", "帮我再核对一下华东区总计。", created_at=t0 + timedelta(seconds=50))
    builder = MySQLContextBuilder(store=store)
    ctx = builder.build_prompt_message_context(user_id="u1", session_id="s-a3", query="核对华东区总计")

    assert ctx.queried_history_rows == 3  # 仅读取游标 id=8 之后的 3 条，而非 11 条全量！
    assert len(ctx.history_messages) == 3
    assert "华东区" in ctx.volatile_context
    assert "有效约束" in ctx.volatile_context
    assert "<!-- summary_meta:" not in ctx.volatile_context  # 内部游标元数据不污染模型输入
    assert ctx.summary_source_message_ids == (1, 2, 3, 4, 5, 6, 7, 8)

    # 边界失效（模拟删除了游标消息 id=8）-> 自动重建而不是崩溃或跳过
    store.messages = [m for m in store.messages if m.id != 8]
    rebuilt = store.refresh(user_id="u1", session_id="s-a3", keep_messages=1, token_threshold=20)
    assert rebuilt is not None
    assert parse_structured_summary(rebuilt.summary_text).last_message_id == 9
