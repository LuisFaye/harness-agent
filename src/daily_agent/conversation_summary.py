"""会话历史的规则型压缩（不调用 LLM）。

使用场景
--------
1. MySQLContextBuilder：组装上下文时，对「滑动窗口」之外的旧消息做现场摘要；
2. MySQLMemoryStore.refresh_conversation_summary：每次 ask 成功后把摘要持久化到
   conversation_session_summaries，下次直接读取，避免重复计算。

压缩策略
--------
- 按 role 分成用户/助手两组，各取最近若干条 snippet（去重、截断）；
- 输出 1～2 行中文，例如「前文用户提到：…」「前文助手结论：…」；
- 不做语义理解，因此成本低、可预测，但无法保留复杂推理细节。

与「删消息」的区别：conversation_messages 表仍保留全文，只是给模型看时用摘要代替。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import re
from typing import Any

from daily_agent.memory_support import summarize_text_for_title

SUMMARY_META_PREFIX = "<!-- summary_meta:"
SUMMARY_META_SUFFIX = " -->"

_CONSTRAINT_CUES = re.compile(
    r"(?:只算|仅统计|只统计|只看|必须|不要|禁止|控制在|不超过|以内|使用.+口径|按.+汇总|用(?:中文|英文)|输出\s*(?:Excel|PDF|Word|Markdown|JSON))",
    re.IGNORECASE,
)
_REVOKE_CUES = re.compile(
    r"(?:取消|撤销|不再|不用再|去掉|解除|改回|改为不|忽略之前|作废)",
    re.IGNORECASE,
)
_DECISION_CUES = re.compile(r"(?:确认|同意|就按|采用|定为|决定|已确认)", re.IGNORECASE)
_REJECT_CUES = re.compile(r"(?:否决|放弃|不采用|排除|拒绝|不要用)", re.IGNORECASE)
_TODO_CUES = re.compile(r"(?:待办|稍后|接下来需要|还需要|下一步|待确认|待核实)", re.IGNORECASE)
_BLOCKER_CUES = re.compile(r"(?:阻碍|失败|报错|超时|缺失|无权限|无法打开|未读)", re.IGNORECASE)
_FILE_REF_RE = re.compile(
    r"(?:[\w\u4e00-\u9fff./-]+\.(?:xlsx|xls|csv|pdf|docx|md|json|txt|py))",
    re.IGNORECASE,
)
_EVIDENCE_REF_RE = re.compile(r"\bev-[A-Za-z0-9_-]+\b")


@dataclass(frozen=True)
class StructuredConversationSummary:
    """结构化会话摘要（阶段 1.2 · S2），固定保留目标、约束、决策、证据与来源游标。"""

    goals: tuple[str, ...] = ()
    active_constraints: tuple[str, ...] = ()
    confirmed_decisions: tuple[str, ...] = ()
    rejected_options: tuple[str, ...] = ()
    completed_steps: tuple[str, ...] = ()
    pending_items: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    related_files: tuple[str, ...] = ()
    source_message_ids: tuple[int, ...] = ()
    last_message_id: int | None = None
    last_message_created_at: str | None = None
    user_tail: tuple[str, ...] = ()
    assistant_tail: tuple[str, ...] = ()

    def to_meta_dict(self) -> dict[str, Any]:
        return {
            "version": 2,
            "goals": list(self.goals),
            "active_constraints": list(self.active_constraints),
            "confirmed_decisions": list(self.confirmed_decisions),
            "rejected_options": list(self.rejected_options),
            "completed_steps": list(self.completed_steps),
            "pending_items": list(self.pending_items),
            "blockers": list(self.blockers),
            "related_files": list(self.related_files),
            "source_message_ids": list(self.source_message_ids),
            "last_message_id": self.last_message_id,
            "last_message_created_at": self.last_message_created_at,
            "user_tail": list(self.user_tail),
            "assistant_tail": list(self.assistant_tail),
        }

    def render_lines(self, *, include_meta: bool = True) -> list[str]:
        lines: list[str] = []
        if self.goals:
            lines.append(f"目标：{'；'.join(self.goals)}")
        if self.active_constraints:
            lines.append(f"有效约束：{'；'.join(self.active_constraints)}")
        if self.confirmed_decisions:
            lines.append(f"已确认决策：{'；'.join(self.confirmed_decisions)}")
        if self.rejected_options:
            lines.append(f"否决与撤销：{'；'.join(self.rejected_options)}")
        if self.completed_steps:
            lines.append(f"已完成步骤及证据：{'；'.join(self.completed_steps)}")
        if self.pending_items:
            lines.append(f"待办：{'；'.join(self.pending_items)}")
        if self.blockers:
            lines.append(f"阻碍：{'；'.join(self.blockers)}")
        if self.related_files:
            lines.append(f"相关文件：{'、'.join(self.related_files)}")
        if self.user_tail:
            lines.append(f"前文用户提到：{'；'.join(self.user_tail)}")
        if self.assistant_tail:
            lines.append(f"前文助手结论：{'；'.join(self.assistant_tail)}")
        if self.source_message_ids:
            ids_str = ",".join(f"#{mid}" for mid in self.source_message_ids[-12:])
            lines.append(f"来源消息编号：{ids_str}")
        if include_meta:
            meta_json = json.dumps(self.to_meta_dict(), ensure_ascii=False, separators=(",", ":"))
            lines.append(f"{SUMMARY_META_PREFIX}{meta_json}{SUMMARY_META_SUFFIX}")
        return lines


def parse_structured_summary(summary_text: str | None) -> StructuredConversationSummary | None:
    """从持久化 summary_text 中解析结构化摘要与游标边界；旧版纯文本摘要返回 None。"""
    if not summary_text:
        return None
    for line in reversed(str(summary_text).splitlines()):
        stripped = line.strip()
        if stripped.startswith(SUMMARY_META_PREFIX) and stripped.endswith(SUMMARY_META_SUFFIX):
            raw = stripped[len(SUMMARY_META_PREFIX) : -len(SUMMARY_META_SUFFIX)]
            try:
                data = json.loads(raw)
            except ValueError:
                return None
            if not isinstance(data, dict):
                return None
            return StructuredConversationSummary(
                goals=tuple(data.get("goals") or ()),
                active_constraints=tuple(data.get("active_constraints") or ()),
                confirmed_decisions=tuple(data.get("confirmed_decisions") or ()),
                rejected_options=tuple(data.get("rejected_options") or ()),
                completed_steps=tuple(data.get("completed_steps") or ()),
                pending_items=tuple(data.get("pending_items") or ()),
                blockers=tuple(data.get("blockers") or ()),
                related_files=tuple(data.get("related_files") or ()),
                source_message_ids=tuple(int(x) for x in (data.get("source_message_ids") or ()) if isinstance(x, int)),
                last_message_id=data.get("last_message_id"),
                last_message_created_at=data.get("last_message_created_at"),
                user_tail=tuple(data.get("user_tail") or ()),
                assistant_tail=tuple(data.get("assistant_tail") or ()),
            )
    return None


def visible_summary_lines(summary_text: str | None) -> list[str]:
    """返回面向模型与前端展示的摘要行（剥离内部游标元信息行）。"""
    if not summary_text:
        return []
    return [
        line
        for line in str(summary_text).splitlines()
        if line.strip() and not line.strip().startswith(SUMMARY_META_PREFIX)
    ]


def merge_structured_summary(
    messages: list[Any],
    *,
    previous: StructuredConversationSummary | None = None,
) -> StructuredConversationSummary:
    """增量合并旧结构化摘要与新一批窗口外消息，处理约束新增、撤销与来源追踪。"""
    goals = list(previous.goals) if previous else []
    constraints = list(previous.active_constraints) if previous else []
    decisions = list(previous.confirmed_decisions) if previous else []
    rejected = list(previous.rejected_options) if previous else []
    completed = list(previous.completed_steps) if previous else []
    pending = list(previous.pending_items) if previous else []
    blockers = list(previous.blockers) if previous else []
    files = list(previous.related_files) if previous else []
    source_ids = list(previous.source_message_ids) if previous else []
    user_tail = list(previous.user_tail) if previous else []
    assistant_tail = list(previous.assistant_tail) if previous else []
    last_id = previous.last_message_id if previous else None
    last_created_at = previous.last_message_created_at if previous else None

    for item in messages:
        role = str(getattr(item, "role", "") or "").lower()
        content = str(getattr(item, "content", "") or "").strip()
        if not content:
            continue
        msg_id = getattr(item, "id", None)
        created_at = getattr(item, "created_at", None)
        if isinstance(msg_id, int):
            if msg_id not in source_ids:
                source_ids.append(msg_id)
            last_id = msg_id
        if created_at is not None:
            last_created_at = (
                created_at.isoformat() if isinstance(created_at, datetime) else str(created_at)
            )
        tag = f"[#{msg_id}]" if isinstance(msg_id, int) else ""

        for file_ref in _FILE_REF_RE.findall(content):
            _append_unique(files, file_ref, limit=12)

        snippet = compact_text(content, 110)
        if role == "user":
            _append_unique(user_tail, snippet, limit=3)
            if not goals and len(snippet) >= 4:
                _append_unique(goals, f"{snippet}{tag}", limit=3)

            # 按句拆分，准确识别单句中的约束新增或撤销
            for clause in _split_clauses(content):
                clause_text = compact_text(clause, 100)
                if not clause_text:
                    continue
                if _REVOKE_CUES.search(clause_text):
                    removed = _revoke_matching_constraints(constraints, clause_text)
                    for r in removed:
                        _append_unique(rejected, f"已撤销约束：{r}{tag}", limit=8)
                    if not removed:
                        _append_unique(rejected, f"{clause_text}{tag}", limit=8)
                elif _REJECT_CUES.search(clause_text):
                    _append_unique(rejected, f"{clause_text}{tag}", limit=8)
                elif _CONSTRAINT_CUES.search(clause_text):
                    _append_unique(constraints, f"{clause_text}{tag}", limit=8)
                if _DECISION_CUES.search(clause_text) and not _REVOKE_CUES.search(clause_text):
                    _append_unique(decisions, f"{clause_text}{tag}", limit=6)
                if _TODO_CUES.search(clause_text):
                    _append_unique(pending, f"{clause_text}{tag}", limit=6)
        elif role == "assistant":
            _append_unique(assistant_tail, snippet, limit=3)
            evidences = _EVIDENCE_REF_RE.findall(content)
            if evidences or any(w in content for w in ("已完成", "已生成", "已读取", "已整理", "汇总结果")):
                ev_suffix = f"（证据：{','.join(evidences[:3])}）" if evidences else ""
                _append_unique(completed, f"{compact_text(content, 90)}{ev_suffix}{tag}", limit=6)
            if _BLOCKER_CUES.search(content):
                _append_unique(blockers, f"{compact_text(content, 90)}{tag}", limit=5)

    return StructuredConversationSummary(
        goals=tuple(goals),
        active_constraints=tuple(constraints),
        confirmed_decisions=tuple(decisions),
        rejected_options=tuple(rejected),
        completed_steps=tuple(completed),
        pending_items=tuple(pending),
        blockers=tuple(blockers),
        related_files=tuple(files),
        source_message_ids=tuple(source_ids[-50:]),
        last_message_id=last_id,
        last_message_created_at=last_created_at,
        user_tail=tuple(user_tail[-3:]),
        assistant_tail=tuple(assistant_tail[-3:]),
    )


def _split_clauses(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[。！？；;\n]+", str(text or "")) if part.strip()]


def _revoke_matching_constraints(constraints: list[str], revoke_clause: str) -> list[str]:
    """根据撤销子句中的核心词移除已失效约束，避免旧约束继续生效。"""
    removed: list[str] = []
    # 提取撤销句中的有效双字中文词与英文词
    revoke_norm = revoke_clause.lower()
    revoke_tokens = {
        tok
        for tok in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", revoke_norm)
        if tok not in {"取消", "撤销", "不再", "不用", "去掉", "限制", "约束", "要求", "之前", "前面", "刚才", "那个"}
    }
    # 同时切 2-gram 提高中文短语命中（如“字数”“英文”“华东”）
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", revoke_norm):
        for idx in range(len(seg) - 1):
            gram = seg[idx : idx + 2]
            if gram not in {"取消", "撤销", "不再", "不用", "去掉", "限制", "约束", "要求", "之前", "前面", "刚才", "那个"}:
                revoke_tokens.add(gram)

    kept: list[str] = []
    for item in constraints:
        item_norm = item.lower()
        if any(tok in item_norm for tok in revoke_tokens):
            removed.append(item)
        else:
            kept.append(item)
    constraints[:] = kept
    return removed


def _append_unique(target: list[str], value: str, *, limit: int) -> None:
    cleaned = " ".join(str(value or "").split()).strip()
    if not cleaned:
        return
    if cleaned in target:
        return
    target.append(cleaned)
    if len(target) > limit:
        del target[: len(target) - limit]


def format_conversation_message(item) -> str:
    """把单条 DB 消息格式化为「用户: …」/「助手: …」一行，供最近会话窗口使用。"""
    label = "用户" if item.role == "user" else "助手" if item.role == "assistant" else item.role
    return f"{label}: {compact_text(item.content, 220)}"


def compress_conversation_history(
    messages,
    *,
    previous_summary_text: str | None = None,
    include_meta: bool = True,
) -> list[str]:
    """把一批历史消息增量压成结构化摘要行（兼容旧调用方签名）。"""
    if not messages:
        return []
    prev = parse_structured_summary(previous_summary_text)
    merged = merge_structured_summary(list(messages), previous=prev)
    lines = merged.render_lines(include_meta=include_meta)
    if not lines:
        return [f"前文共有 {len(messages)} 条消息，已自动压缩。"]
    return lines


def compact_text(text: str, max_chars: int) -> str:
    """空白归一化后按字符截断，用于控制单条 snippet 长度。"""
    return " ".join(text.split())[:max_chars]


def join_tail_unique(items: list[str], limit: int) -> str:
    """从列表尾部取最多 limit 条去重 snippet，用分号连接（保持时间顺序）。"""
    kept: list[str] = []
    seen: set[str] = set()
    for item in reversed(items):
        normalized = " ".join(item.split())
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        kept.append(normalized)
        if len(kept) >= limit:
            break
    return "；".join(reversed(kept))


# 无独立主题的短跟进语：首个有效主题产生前，遇到这类内容时继续向后查找；
# 一旦命中有效主题，后续普通追问不会改变标题。
_FOLLOW_UP_PHRASES = frozenset(
    {
        "好",
        "好的",
        "你好",
        "您好",
        "可以",
        "嗯",
        "嗯嗯",
        "哦",
        "哦哦",
        "行",
        "行吧",
        "没问题",
        "是的",
        "对",
        "对的",
        "确认",
        "知道了",
        "收到",
        "明白",
        "明白了",
        "继续",
        "继续吧",
        "请继续",
        "好的继续",
        "可以继续",
        "继续执行",
        "重试",
        "重试一下",
        "再来一次",
        "ok",
        "okay",
    }
)

# Markdown 标题 / 列表符号：只去掉行首的标记符本身，保留后面的正文。
_MARKDOWN_LEADING_PATTERN = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+|\d{1,3}[.、)]\s+)")

# 常见对话式前缀：只做有界剥离（最多 3 轮），避免误删正常正文。
_CONVERSATION_PREFIX_PATTERN = re.compile(
    r"^(?:你好[，,、\s]+|您好[，,、\s]+)?"
    r"(?:请\s*帮我|请\s*帮忙|请\s*麻烦你|帮我一下|帮帮忙|麻烦你|请你|请问|帮我|帮忙)?"
)

_TITLE_PUNCTUATION = " \t\n\r，,。.；;：:！!？?、…—"

# 句子结束符：中文句号/感叹号/问号与中英文感叹号、问号直接作为句末；
# 英文句号仅在后面是空白/换行/字符串结尾时视为句末，避免把数字小数点
# 或域名中的点当作句界；标题只保留第一句。
_SENTENCE_END_PATTERN = re.compile(r"[。！？!?]|\.(?=\s|$)")

# 首句本身过短、只有社交意图时，直接显示原文没有区分度。这里仅匹配完整短句，
# 避免把「你好，帮我排查问题」误归类成寒暄；普通任务仍走下面的标题清理逻辑。
_SEMANTIC_TITLE_RULES = (
    (re.compile(r"^(?:你|您)?好(?:呀|啊|哇)?$|^(?:hi|hello|hey)$", re.IGNORECASE), "用户打招呼"),
    (re.compile(r"^(?:谢谢|多谢|感谢)(?:你|您)?(?:了|啦|啊)?$", re.IGNORECASE), "用户表示感谢"),
    (re.compile(r"^(?:再见|拜拜|回头见|bye|goodbye)$", re.IGNORECASE), "用户结束对话"),
    (re.compile(r"^(?:你是谁|你叫什么|介绍一下你自己)$", re.IGNORECASE), "了解助手身份"),
    (re.compile(r"^(?:你能做什么|你会做什么|你有哪些能力|你有什么功能)$", re.IGNORECASE), "了解助手能力"),
)


def _first_sentence(text: str) -> str:
    """提取清洗后文本的第一句话，作为会话标题候选。

    句界规则：
    - 优先按最早出现的中文句号、感叹号、问号或中英文感叹号、问号截取第一句话；
    - 英文句号只在后面是空白/换行/字符串结尾时视为句末，避免数字小数点
      （如 1.2.3）和域名（如 example.com）中的点被误判为句界；
    - 若当前行没有句末符号，则把换行也视作句界，只取第一行；
    - 去掉句末符号本身并归一化空白，避免多行/多句正文拼进标题。
    返回空字符串表示当前文本没有可用句子。
    """
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _SENTENCE_END_PATTERN.search(line)
        if match:
            first_sentence = line[: match.start()].strip()
            if first_sentence:
                return " ".join(first_sentence.split())
        else:
            return " ".join(line.split())
    return ""


def _clean_title_text(text: str) -> str:
    """保守清理消息正文，只保留第一句话，产出适合做标题的单行文本。"""
    lines: list[str] = []
    in_fence = False
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence:
            lines.append(_MARKDOWN_LEADING_PATTERN.sub("", line))
    text = "\n".join(lines)
    for _ in range(3):
        cleaned = _CONVERSATION_PREFIX_PATTERN.sub("", text, count=1)
        if cleaned == text:
            break
        text = cleaned
    return _first_sentence(text)


def _is_follow_up(text: str) -> bool:
    """判断清理后的消息是否只是无独立主题的短跟进。"""
    normalized = text.strip(_TITLE_PUNCTUATION).lower()
    return normalized in _FOLLOW_UP_PHRASES


def _semantic_title(text: str) -> str:
    """把完整的短社交句归纳为有区分度的会话标题。"""
    normalized = " ".join(str(text or "").split()).strip(_TITLE_PUNCTUATION)
    for pattern, title in _SEMANTIC_TITLE_RULES:
        if pattern.fullmatch(normalized):
            return title
    return ""


def summarize_session_title(user_messages: list[str], fallback: str = "", max_chars: int = 36) -> str:
    """按时间正序从 user 消息中归纳会话侧栏标题。

    user_messages: 该会话的 user 消息正文，按时间正序（最早在前）传入；
    只取第一个有效文本作为标题：跳过空白或纯寒暄/确认词后继续向后查找，
    一旦命中有效主题就立即返回，保证标题由首次有效用户文本决定；
    有效文本会先做 Markdown/代码围栏/对话前缀清理，再只保留第一句话
    （以最早出现的句末符号为界：中文句号、感叹号、问号及中英文感叹号、问号
    直接生效，英文句号仅在后面是空白/换行/结尾时生效，必要时换行也视为句界）；
    fallback: 没有任何有效 user 消息时的兜底文本（例如最后一条消息或 session_id）；
    max_chars: 标题长度上限，默认与 summarize_text_for_title 保持一致。

    返回: 单行短标题；长度截断和空值兜底仍复用 summarize_text_for_title。
    """
    for message in user_messages:
        cleaned = _clean_title_text(message)
        semantic_title = _semantic_title(cleaned)
        if semantic_title:
            return semantic_title
        if not cleaned or _is_follow_up(cleaned):
            continue
        return summarize_text_for_title(cleaned, max_chars=max_chars)
    return summarize_text_for_title(fallback, max_chars=max_chars)
