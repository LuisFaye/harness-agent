"""长期记忆的相关性检索、过期/暂停过滤与原因标注（阶段 1.1 · S5）。

设计：
- 先过滤已过期、已暂停或被抑制的候选，再按词项重合度、子串命中与时效性排序并去重；
- 无命中时返回空列表，不强行塞入无关记忆；
- 返回结构化匹配原因，便于在回答详情与 S5 实验中追溯采用依据。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Iterable

from daily_agent.memory_models import MemoryRecord

_LATIN_TOKEN_RE = re.compile(r"[a-zA-Z0-9_./-]{2,}")
_CHINESE_RE = re.compile(r"[\u4e00-\u9fff]+")
_STOP_TERMS = {
    "什么",
    "怎么",
    "可以",
    "这个",
    "那个",
    "用户",
    "记住",
    "告诉",
    "知道",
    "一下",
    "请问",
}


@dataclass(frozen=True)
class MemoryMatch:
    record: MemoryRecord
    score: float
    matched_terms: tuple[str, ...]
    reason: str


def select_relevant_memory_matches(
    query: str,
    records: Iterable[MemoryRecord],
    *,
    limit: int = 5,
    char_budget: int | None = None,
    suppressed_texts: set[str] | None = None,
    now: datetime | None = None,
) -> list[MemoryMatch]:
    """按相关性、时效性、去重与篇幅筛选候选记忆，并给出每条命中原因。"""
    candidates = list(records)
    if limit <= 0 or not candidates:
        return []

    ref_now = _utc_naive(now)
    suppressed = {str(s).strip() for s in (suppressed_texts or set()) if str(s).strip()}

    active_candidates: list[MemoryRecord] = []
    for record in candidates:
        text = str(record.memory_text or "").strip()
        if not text or text in suppressed:
            continue
        if getattr(record, "paused", False):
            continue
        if record.expires_at is not None and _utc_naive(record.expires_at) <= ref_now:
            continue
        active_candidates.append(record)

    if not active_candidates:
        return []

    query_terms = _terms(query)
    if not query_terms:
        # 空查询兼容：按时间倒序去重返回
        return _dedupe_and_budget(
            [
                MemoryMatch(record=r, score=1.0, matched_terms=(), reason="近期有效记忆")
                for r in active_candidates
            ],
            limit=limit,
            char_budget=char_budget,
        )

    scored: list[tuple[float, int, MemoryMatch]] = []
    query_compact = _compact(query)
    for index, record in enumerate(active_candidates):
        text = str(record.memory_text or "").strip()
        memory_terms = _terms(text)
        overlap = sorted(query_terms.intersection(memory_terms))
        score = float(sum(max(1, len(term)) for term in overlap))
        memory_compact = _compact(text)
        exact_hit = bool(query_compact and (query_compact in memory_compact or memory_compact in query_compact))
        if exact_hit:
            score += 10.0
        if score > 0:
            # 轻微时效加分（靠前越新），但不盖过核心关键词匹配
            recency_bonus = max(0.0, 0.5 - index * 0.01)
            reason = (
                f"命中关键词：{'、'.join(overlap[:4])}"
                if overlap
                else "正文高度相关"
            )
            scored.append(
                (
                    score + recency_bonus,
                    -index,
                    MemoryMatch(
                        record=record,
                        score=round(score + recency_bonus, 3),
                        matched_terms=tuple(overlap[:6]),
                        reason=reason,
                    ),
                )
            )
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return _dedupe_and_budget([item[2] for item in scored], limit=limit, char_budget=char_budget)


def select_relevant_memories(
    query: str,
    records: Iterable[MemoryRecord],
    *,
    limit: int = 5,
    char_budget: int | None = None,
    suppressed_texts: set[str] | None = None,
    now: datetime | None = None,
) -> list[str]:
    matches = select_relevant_memory_matches(
        query,
        records,
        limit=limit,
        char_budget=char_budget,
        suppressed_texts=suppressed_texts,
        now=now,
    )
    return [m.record.memory_text for m in matches]


def _dedupe_and_budget(
    matches: list[MemoryMatch],
    *,
    limit: int,
    char_budget: int | None,
) -> list[MemoryMatch]:
    selected: list[MemoryMatch] = []
    seen_compact: set[str] = set()
    used_chars = 0
    for match in matches:
        key = _compact(match.record.memory_text)
        if not key or key in seen_compact:
            continue
        text_len = len(match.record.memory_text)
        if char_budget is not None and selected and used_chars + text_len > char_budget:
            continue
        seen_compact.add(key)
        selected.append(match)
        used_chars += text_len
        if len(selected) >= limit:
            break
    return selected


def _utc_naive(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _terms(value: str) -> set[str]:
    text = str(value or "").lower()
    terms = {token for token in _LATIN_TOKEN_RE.findall(text) if token not in _STOP_TERMS}
    for segment in _CHINESE_RE.findall(text):
        if len(segment) == 1:
            continue
        terms.update(segment[index : index + 2] for index in range(len(segment) - 1))
    return {term for term in terms if term and term not in _STOP_TERMS}


def _compact(value: str) -> str:
    return "".join(str(value or "").lower().split())
