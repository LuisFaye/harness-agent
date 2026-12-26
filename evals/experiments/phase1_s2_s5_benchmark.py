"""阶段 1.4（S2、S5）离线对照实验：上下文策略四路对照 + 记忆策略三路对照。

严格遵循方案 1.4 约定：
- 仅运行确定性离线对照，缺失真实供应商缓存数据时显式记为 unknown，不宣称缓存命中提升；
- 每次只改变一个因素，保留可复查的 JSON 与 Markdown 报告。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from daily_agent.context import MySQLContextBuilder, estimate_text_tokens
from daily_agent.conversation_summary import (
    compact_text,
    compress_conversation_history,
    join_tail_unique,
    visible_summary_lines,
)
from daily_agent.memory_extractor import RuleBasedMemoryExtractor, persist_extracted_memories
from daily_agent.memory_models import ConversationMessage, ConversationSummary, MemoryRecord, Preference
from daily_agent.memory_retrieval import select_relevant_memories
from daily_agent.memory_scopes import MemoryScopeStore, SCOPE_TIMED, SCOPE_TURN


def run_s2_context_experiment(*, token_budget: int = 550) -> dict[str, Any]:
    """同一长会话（含早期双约束、长工具返回、中途撤销一条约束与跨轮追问）对比四种上下文策略。"""
    t0 = datetime(2026, 12, 26, 9, 0, 0, tzinfo=timezone.utc)
    long_tool_body = "工具明细记录：部门销售流水" + "；华东区门店明细数据=1350万元" * 28
    messages = [
        ConversationMessage(1, "s-exp", "user", "分析 oct.xlsx 和 nov.xlsx 月报。只算华东区；回答控制在 50 字以内。", t0),
        ConversationMessage(2, "s-exp", "assistant", f"已读取 oct.xlsx（证据 ev-monthly-001）。{long_tool_body}", t0 + timedelta(seconds=5)),
        ConversationMessage(3, "s-exp", "user", "继续检查 nov.xlsx 的华东区数据。", t0 + timedelta(seconds=15)),
        ConversationMessage(4, "s-exp", "assistant", "已读取 nov.xlsx（证据 ev-monthly-002），华东区合计 1350。", t0 + timedelta(seconds=20)),
        ConversationMessage(5, "s-exp", "user", "取消 50 字以内的字数限制，后续可以展开解释原因。", t0 + timedelta(seconds=30)),
        ConversationMessage(6, "s-exp", "assistant", "好的，已取消字数限制，仍保持只算华东区口径。", t0 + timedelta(seconds=35)),
        ConversationMessage(7, "s-exp", "user", "先列出三个核对重点。", t0 + timedelta(seconds=45)),
        ConversationMessage(8, "s-exp", "assistant", "重点：1. 部门映射 2. 单位换算 3. 合计复核。", t0 + timedelta(seconds=50)),
        ConversationMessage(9, "s-exp", "user", "再确认一下最终交付格式。", t0 + timedelta(seconds=60)),
        ConversationMessage(10, "s-exp", "assistant", "将输出可重开的 Excel 和三条来源可追溯结论。", t0 + timedelta(seconds=65)),
    ]
    recent_tail = messages[-2:]
    older = messages[:-2]

    # 1) 完整历史（超出预算时显式标记超限，不静默截断）
    full_text = "\n".join(f"{m.role}: {m.content}" for m in messages)
    full_tokens = estimate_text_tokens(full_text)
    full_overflow = full_tokens > token_budget

    # 2) 近期窗口（仅最后 2 条）
    recent_text = "\n".join(f"{m.role}: {m.content}" for m in recent_tail)
    recent_tokens = estimate_text_tokens(recent_text)

    # 3) 旧版普通摘要（90 字截断取最近 3 条）+ 近期消息
    legacy_user = [compact_text(m.content, 90) for m in older if m.role == "user"]
    legacy_asst = [compact_text(m.content, 90) for m in older if m.role == "assistant"]
    legacy_summary = "\n".join(
        [
            f"前文用户提到：{join_tail_unique(legacy_user, 3)}",
            f"前文助手结论：{join_tail_unique(legacy_asst, 3)}",
        ]
    )
    legacy_text = legacy_summary + "\n" + recent_text
    legacy_tokens = estimate_text_tokens(legacy_text)

    # 4) 阶段 1.2 结构化摘要 + 近期消息 + 证据编号回读 + 稳定前缀布局
    structured_lines = visible_summary_lines("\n".join(compress_conversation_history(older)))
    structured_summary = "\n".join(structured_lines)
    structured_text = structured_summary + "\n" + recent_text
    structured_tokens = estimate_text_tokens(structured_text)

    # 验证稳定前缀属性：新增记忆时 session_context 前缀零变化
    class _PrefixStore:
        def __init__(self, mems):
            self._mems = mems

        def list_preferences(self, user_id):
            return [Preference(key="response_language", value="中文")]

        def list_memories(self, user_id, limit=50):
            return [MemoryRecord(id=i + 1, memory_text=t, source="auto") for i, t in enumerate(self._mems)]

        def list_conversation_messages(self, user_id, session_id, limit=None):
            return list(reversed(recent_tail))

        def get_conversation_summary(self, user_id, session_id):
            return ConversationSummary(user_id, session_id, "\n".join(compress_conversation_history(older)), len(older))

    ctx_before = MySQLContextBuilder(store=_PrefixStore(["月报采用双区口径"])).build_prompt_message_context(
        user_id="u1", session_id="s-exp", query="核对月报口径"
    )
    ctx_after = MySQLContextBuilder(store=_PrefixStore(["月报采用双区口径", "华东区含上海和江苏"])).build_prompt_message_context(
        user_id="u1", session_id="s-exp", query="核对月报口径"
    )
    stable_prefix_preserved = ctx_before.session_context == ctx_after.session_context

    def _check_strategy(name: str, text: str, tokens: int, overflow: bool, *, structured: bool = False) -> dict[str, Any]:
        # 有效约束“只算华东区”是否在输入中可见；已撤销的“50 字”是否在有效约束区被清除
        active_kept = ("只算华东区" in text) and not overflow
        if structured:
            active_line = next((line for line in text.splitlines() if line.startswith("有效约束：")), "")
            revoked_cleared = ("50 字" not in active_line) and ("已撤销约束" in text)
        else:
            # 非结构化策略未将已撤销约束从有效约束区剥离
            revoked_cleared = False
        evidence_preserved = ("ev-monthly-001" in text) and not overflow
        return {
            "strategy": name,
            "estimated_tokens": tokens,
            "token_budget": token_budget,
            "overflow": overflow,
            "active_constraint_retained": active_kept,
            "revoked_constraint_cleared": revoked_cleared,
            "evidence_ref_preserved": evidence_preserved,
            "provider_cache_hits": "unknown (offline replay)",
        }

    return {
        "experiment": "S2_context_strategies",
        "token_budget": token_budget,
        "message_count": len(messages),
        "stable_prefix_preserved_on_memory_write": stable_prefix_preserved,
        "strategies": [
            _check_strategy("full_history", full_text, full_tokens, full_overflow),
            _check_strategy("recent_window_only", recent_text, recent_tokens, recent_tokens > token_budget),
            _check_strategy("legacy_summary_plus_recent", legacy_text, legacy_tokens, legacy_tokens > token_budget),
            _check_strategy(
                "structured_summary_plus_recent",
                structured_text,
                structured_tokens,
                structured_tokens > token_budget,
                structured=True,
            ),
        ],
    }


def run_s5_memory_experiment() -> dict[str, Any]:
    """五类输入（临时、长期、限时冲突、过期、无相关）对比三种记忆召回策略。"""
    t0 = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
    extractor = RuleBasedMemoryExtractor()

    # 写入准确性检查
    temp_out = extractor.extract("这次用英文回答，下次还是中文", now=t0)
    timed_out = extractor.extract("记住 3 天，用英文回答", now=t0)
    long_out = extractor.extract("以后默认用中文回答", now=t0)
    write_checks = {
        "temp_does_not_write_long_term": all(item.scope == SCOPE_TURN for item in temp_out),
        "timed_has_expiry_and_timed_scope": any(item.scope == SCOPE_TIMED and item.expires_at is not None for item in timed_out),
        "long_term_writes_user_scope": any(item.key == "response_language" and item.is_long_term for item in long_out),
    }

    # 构造记忆库：1 条相关旧事实 + 1 条已过期事实 + 1 条已暂停事实 + 10 条较新无关干扰事实
    records = [
        MemoryRecord(id=100 + i, memory_text=f"日常杂记 #{i}：今天中午喝了美式咖啡", source="auto", created_at=t0 - timedelta(minutes=i))
        for i in range(10)
    ]
    records.append(
        MemoryRecord(
            id=3,
            memory_text="过期的财务月报口径：仅看去年测试库",
            source="auto",
            created_at=t0 - timedelta(days=5),
            expires_at=t0 - timedelta(hours=2),
        )
    )
    records.append(
        MemoryRecord(
            id=2,
            memory_text="财务月报需要同时核对华东与华北两个大区",
            source="manual",
            created_at=t0 - timedelta(days=10),
            expires_at=None,
        )
    )
    paused_text = "财务月报输出前必须抄送已离职同事"
    records.append(
        MemoryRecord(
            id=1,
            memory_text=paused_text,
            source="manual",
            created_at=t0 - timedelta(days=2),
            expires_at=None,
        )
    )

    # 共享前置过滤：过期过滤（所有组共同执行，1.4 约定）
    non_expired = [r for r in records if r.expires_at is None or r.expires_at > t0]
    query_related = "财务月报要核对哪些大区？"
    query_unrelated = "请用三句话解释什么是 HTTP 状态码"

    # 1) recent_5：直接取最近 5 条
    recent_related = [r.memory_text for r in non_expired[:5]]
    recent_unrelated = [r.memory_text for r in non_expired[:5]]

    # 2) relevance_top_5：按相关性取前 5（未应用暂停/抑制过滤）
    rel_related = select_relevant_memories(query_related, non_expired, limit=5, now=t0)
    rel_unrelated = select_relevant_memories(query_unrelated, non_expired, limit=5, now=t0)

    # 3) relevance_plus_scope_and_conflict：相关性 + 暂停/抑制 + 限时冲突合并
    scope_store = MemoryScopeStore(in_memory=True)
    scope_store.suppress_legacy_memory(user_id="u1", text=paused_text)
    scope_store.upsert_entry(
        user_id="u1",
        scope=SCOPE_TIMED,
        kind="preference",
        key="response_language",
        value="英文",
        expires_at=t0 + timedelta(days=3),
    )
    _, suppressed_texts = scope_store.suppressed_snapshot("u1")
    full_related = select_relevant_memories(
        query_related, non_expired, limit=5, suppressed_texts=suppressed_texts, now=t0
    )
    full_unrelated = select_relevant_memories(
        query_unrelated, non_expired, limit=5, suppressed_texts=suppressed_texts, now=t0
    )
    eff_within, _ = scope_store.resolve_effective_preferences(
        user_id="u1",
        base_preferences=[Preference(key="response_language", value="中文")],
        now=t0 + timedelta(days=1),
    )
    eff_expired, _ = scope_store.resolve_effective_preferences(
        user_id="u1",
        base_preferences=[Preference(key="response_language", value="中文")],
        now=t0 + timedelta(days=5),
    )
    timed_conflict_ok = (
        any(p.key == "response_language" and p.value == "英文" for p in eff_within)
        and any(p.key == "response_language" and p.value == "中文" for p in eff_expired)
    )

    target_fact = "财务月报需要同时核对华东与华北两个大区"

    def _score_strategy(name: str, rel_out: list[str], unrel_out: list[str], *, timed_ok: bool) -> dict[str, Any]:
        return {
            "strategy": name,
            "expected_fact_hit": target_fact in rel_out,
            "paused_or_forbidden_leaked": paused_text in rel_out,
            "irrelevant_count_on_related_query": sum(1 for t in rel_out if t != target_fact),
            "irrelevant_count_on_unrelated_query": len(unrel_out),
            "timed_override_and_recovery_ok": timed_ok,
        }

    return {
        "experiment": "S5_memory_strategies",
        "write_accuracy": write_checks,
        "strategies": [
            _score_strategy("recent_5", recent_related, recent_unrelated, timed_ok=False),
            _score_strategy("relevance_top_5", rel_related, rel_unrelated, timed_ok=False),
            _score_strategy("relevance_plus_scope_and_conflict", full_related, full_unrelated, timed_ok=timed_conflict_ok),
        ],
    }


def render_markdown(report: dict[str, Any]) -> str:
    s2 = report["s2_context"]
    s5 = report["s5_memory"]
    lines = [
        "# 阶段 1.4 离线对照实验报告（S2 上下文 + S5 记忆）",
        "",
        f"- 生成时间：{report['generated_at']}",
        "- 执行性质：**offline_deterministic_benchmark**（确定性离线对照，真实模型缓存命中与延迟另行实测）",
        "",
        "## 1. S2 上下文策略对照（同一长会话，含早期双约束、长工具输出、约束撤销）",
        "",
        f"- Token 预算：{s2['token_budget']}｜会话消息总数：{s2['message_count']}｜新增记忆时稳定前缀零变化：{s2['stable_prefix_preserved_on_memory_write']}",
        "",
        "| 策略 | 估算 Token | 是否超预算 | 保留有效约束 | 清除已撤销约束 | 保留证据编号 | 供应商缓存命中 |",
        "|---|---:|---|---|---|---|---|",
    ]
    for row in s2["strategies"]:
        lines.append(
            f"| {row['strategy']} | {row['estimated_tokens']} | {row['overflow']} | "
            f"{row['active_constraint_retained']} | {row['revoked_constraint_cleared']} | "
            f"{row['evidence_ref_preserved']} | {row['provider_cache_hits']} |"
        )
    lines.extend(
        [
            "",
            "## 2. S5 记忆策略对照（10 条干扰项 + 过期 + 暂停 + 限时覆盖冲突）",
            "",
            f"- 写入准确性核验：{s5['write_accuracy']}",
            "",
            "| 策略 | 命中目标旧事实 | 泄露已暂停/禁止项 | 相关查询带入无关数 | 无关查询带入数 | 限时覆盖与到期恢复 |",
            "|---|---|---|---:|---:|---|",
        ]
    )
    for row in s5["strategies"]:
        lines.append(
            f"| {row['strategy']} | {row['expected_fact_hit']} | {row['paused_or_forbidden_leaked']} | "
            f"{row['irrelevant_count_on_related_query']} | {row['irrelevant_count_on_unrelated_query']} | "
            f"{row['timed_override_and_recovery_ok']} |"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "s2_context": run_s2_context_experiment(),
        "s5_memory": run_s5_memory_experiment(),
    }
    out_dir = Path(__file__).resolve().parents[1] / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "phase1-s2-s5-report.json"
    md_path = out_dir / "phase1-s2-s5-report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    print(f"PHASE1_BENCH_JSON={json_path}")
    print(f"PHASE1_BENCH_MD={md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
