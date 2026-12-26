"""从用户自然语言中提取明确、稳定且带作用域边界的记忆信息（阶段 1.1 · S5）。

核心规则：
1. 先判有效范围（turn / task / session / timed / user），再提取内容；
2. 含“这次、仅本轮”的要求只影响本轮，绝不写入长期偏好；
3. 含“这个任务/当前任务”的要求只写入任务/会话范围，不污染全局偏好；
4. 带时限的要求（如“记住 3 天，用英文回答”）作为 timed 覆盖保存并携带 expires_at，
   到期后自动恢复底层长期默认偏好；
5. 模糊、无明确长期意愿的临时指令默认不跨会话保存，敏感信息一律拒绝提取。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re

from daily_agent.memory import DEFAULT_USER_ID, MySQLMemoryStore
from daily_agent.memory_scopes import (
    MemoryScopeStore,
    SCOPE_SESSION,
    SCOPE_TASK,
    SCOPE_TIMED,
    SCOPE_TURN,
    SCOPE_USER,
)

MEMORY_KIND_PREFERENCE = "preference"
MEMORY_KIND_FACT = "fact"
MEMORY_ACTION_UPSERT = "upsert"
MEMORY_ACTION_DELETE = "delete"

_SENSITIVE_RE = re.compile(
    r"(?:密码|口令|验证码|身份证|银行卡|私钥|助记词|api[_ -]?key|access[_ -]?token|secret)",
    re.IGNORECASE,
)

# 作用域判定正则（先判范围，再提取内容）
_TURN_ONLY_RE = re.compile(
    r"(?:仅(?:限)?本轮|只(?:在)?本轮|这一?次|本次(?:先|只)?|这轮(?:先|只)?|本轮(?:先|只)?|先用.{1,6}回答.*?(?:下次|以后)还是)",
    re.IGNORECASE,
)
_TASK_SCOPE_RE = re.compile(r"(?:这个任务|本次任务|当前任务|这个项目任务)", re.IGNORECASE)
_SESSION_SCOPE_RE = re.compile(r"(?:这个会话|本次会话|本次对话|当前对话|这次对话)", re.IGNORECASE)
_TIMED_DURATION_RE = re.compile(
    r"(?:(?:记住|保留|有效|持续|未来|接下来|最近|临时)\s*)?(\d{1,4})\s*(天|小时|分钟)(?:内|之内|里)?",
    re.IGNORECASE,
)
_LONG_TERM_MARKER_RE = re.compile(
    r"(?:以后|之后|默认|长期|每次|始终|一直|请记住|帮我记住|记住[：:，,\s])",
    re.IGNORECASE,
)

_EXPLICIT_MEMORY_RE = re.compile(
    r"(?:请(?:你)?|帮我)?记住(?:一下)?(?:未来|接下来)?\s*"
    r"(?:(\d{1,4})\s*(天|小时|分钟))?[：:，,\s]+(.+)$",
    re.IGNORECASE,
)
_EXPLICIT_FORGET_RE = re.compile(r"(?:请(?:你)?|帮我)?(?:忘记|删除|清除)(?:掉)?[：:，,\s]+(.+)$")
_NAME_RE = re.compile(r"(?:我叫|请叫我|以后叫我|称呼我为)\s*([\u4e00-\u9fffA-Za-z0-9_-]{1,32})")
_SELF_IDENTITY_RE = re.compile(
    r"^我是\s*(?!(?:想|要|在|用|来|说|问|做|觉得|认为|希望|需要|可以|不是|为了|刚))"
    r"([\u4e00-\u9fffA-Za-z0-9_-]{1,32})[。！!]?$"
)
_NON_IDENTITY_VALUES = {"谁", "什么", "哪位", "哪个", "哪一个"}
_LANGUAGE_RES = (
    re.compile(r"(?:以后|之后|默认)?(?:请)?(?:都)?(?:用|使用)(中文|英文)(?:来)?(?:回答|回复)"),
    re.compile(r"(?:回答|回复)(?:时)?(?:请)?(?:都)?(?:用|使用)(中文|英文)"),
)
_STYLE_RE = re.compile(r"(?:回答|回复).{0,12}?(简洁|详细|直接|通俗|专业|少用术语)")
_PROJECT_PATH_RE = re.compile(
    r"(?:我的)?(?:常用|默认)?项目路径(?:是|为|：|:)\s*"
    r"((?:/[A-Za-z0-9._~\-/]+)|(?:[A-Za-z]:\\[^\s，。；;]+))"
)
_TIMEZONE_RE = re.compile(r"(?:我的|默认)?时区(?:是|为|：|:)\s*([A-Za-z_+\-/0-9:]{2,64})")
_FORGET_PREFERENCE_PATTERNS = (
    (re.compile(r"(?:忘记|删除|清除)(?:掉)?(?:我的)?(?:名字|称呼)"), "preferred_name"),
    (re.compile(r"(?:忘记|删除|清除)(?:掉)?(?:我的)?(?:身份|自我介绍)"), "self_identity"),
    (re.compile(r"(?:忘记|删除|清除)(?:掉)?(?:我的)?(?:回答语言|语言偏好)"), "response_language"),
    (re.compile(r"(?:忘记|删除|清除)(?:掉)?(?:我的)?(?:回答风格|回复风格)"), "response_style"),
    (re.compile(r"(?:忘记|删除|清除)(?:掉)?(?:我的)?(?:默认项目路径|项目路径)"), "default_project_path"),
    (re.compile(r"(?:忘记|删除|清除)(?:掉)?(?:我的)?时区"), "timezone"),
)


@dataclass(frozen=True)
class ExtractedMemory:
    key: str | None
    value: str
    memory_text: str = ""
    aliases: dict[str, str] = field(default_factory=dict)
    kind: str = MEMORY_KIND_FACT
    action: str = MEMORY_ACTION_UPSERT
    expires_at: datetime | None = None
    scope: str = SCOPE_USER
    source_message: str = ""

    @property
    def is_long_term(self) -> bool:
        return self.scope == SCOPE_USER and self.expires_at is None


class RuleBasedMemoryExtractor:
    """先判定作用域，再提取高置信度通用信息，不把临时要求误写成长期偏好。"""

    def extract(self, text: str, *, now: datetime | None = None) -> list[ExtractedMemory]:
        normalized = " ".join(str(text or "").split()).strip()
        if not normalized or _SENSITIVE_RE.search(normalized):
            return []

        items: list[ExtractedMemory] = []
        for pattern, key in _FORGET_PREFERENCE_PATTERNS:
            if pattern.search(normalized):
                items.append(
                    ExtractedMemory(
                        key=key,
                        value="",
                        kind=MEMORY_KIND_PREFERENCE,
                        action=MEMORY_ACTION_DELETE,
                        scope=SCOPE_USER,
                        source_message=normalized,
                    )
                )

        explicit_forget_match = _EXPLICIT_FORGET_RE.search(normalized)
        if explicit_forget_match:
            memory_text = _clean_explicit_memory(explicit_forget_match.group(1))
            if memory_text:
                items.append(
                    ExtractedMemory(
                        key=None,
                        value=memory_text,
                        memory_text=memory_text,
                        kind=MEMORY_KIND_FACT,
                        action=MEMORY_ACTION_DELETE,
                        scope=SCOPE_USER,
                        source_message=normalized,
                    )
                )

        if items:
            return _deduplicate(items)

        scope, timed_expiry = _classify_scope(normalized, now=now)

        name_match = _NAME_RE.search(normalized)
        if name_match and scope != SCOPE_TURN:
            items.append(
                _preference(
                    "preferred_name",
                    name_match.group(1),
                    scope=SCOPE_TIMED if timed_expiry else scope,
                    expires_at=timed_expiry,
                    source_message=normalized,
                )
            )

        identity_match = _SELF_IDENTITY_RE.fullmatch(normalized)
        if identity_match and identity_match.group(1) not in _NON_IDENTITY_VALUES:
            items.append(
                _preference(
                    "self_identity",
                    identity_match.group(1),
                    scope=SCOPE_USER,
                    source_message=normalized,
                )
            )

        language = _first_match_value(_LANGUAGE_RES, normalized)
        if language:
            lang_scope = scope
            # 模糊语言指令（无“以后/默认/长期/记住”且非限时/任务）默认只作用于本轮，不污染跨会话偏好
            if lang_scope == SCOPE_USER and not _LONG_TERM_MARKER_RE.search(normalized):
                lang_scope = SCOPE_TURN
            items.append(
                _preference(
                    "response_language",
                    language,
                    scope=lang_scope,
                    expires_at=timed_expiry if lang_scope == SCOPE_TIMED else None,
                    source_message=normalized,
                )
            )

        style_match = _STYLE_RE.search(normalized)
        if style_match:
            style_scope = scope
            if style_scope == SCOPE_USER and not (_LONG_TERM_MARKER_RE.search(normalized) or name_match):
                style_scope = SCOPE_TURN
            items.append(
                _preference(
                    "response_style",
                    style_match.group(1),
                    scope=style_scope,
                    expires_at=timed_expiry if style_scope == SCOPE_TIMED else None,
                    source_message=normalized,
                )
            )

        path_match = _PROJECT_PATH_RE.search(normalized)
        if path_match and scope != SCOPE_TURN:
            items.append(
                _preference(
                    "default_project_path",
                    path_match.group(1),
                    scope=SCOPE_TIMED if timed_expiry else scope,
                    expires_at=timed_expiry,
                    source_message=normalized,
                )
            )

        timezone_match = _TIMEZONE_RE.search(normalized)
        if timezone_match and scope != SCOPE_TURN:
            items.append(
                _preference(
                    "timezone",
                    timezone_match.group(1),
                    scope=SCOPE_TIMED if timed_expiry else scope,
                    expires_at=timed_expiry,
                    source_message=normalized,
                )
            )

        # 明确的“请记住：……”保存自然语言事实；带时限时标记为 timed 并携带 expires_at。
        explicit_match = _EXPLICIT_MEMORY_RE.search(normalized)
        if explicit_match and not items:
            memory_text = _clean_explicit_memory(explicit_match.group(3))
            if memory_text:
                fact_expiry = _build_expiry(explicit_match.group(1), explicit_match.group(2), now=now) or timed_expiry
                fact_scope = SCOPE_TIMED if fact_expiry is not None else (
                    scope if scope in {SCOPE_TASK, SCOPE_SESSION} else SCOPE_USER
                )
                items.append(
                    ExtractedMemory(
                        key=None,
                        value=memory_text,
                        memory_text=memory_text,
                        kind=MEMORY_KIND_FACT,
                        expires_at=fact_expiry,
                        scope=fact_scope,
                        source_message=normalized,
                    )
                )
        return _deduplicate(items)


def persist_extracted_memories(
    text: str,
    user_id: str = DEFAULT_USER_ID,
    store: MySQLMemoryStore | None = None,
    *,
    scope_store: MemoryScopeStore | None = None,
    session_id: str | None = None,
    now: datetime | None = None,
) -> list[ExtractedMemory]:
    """按作用域提取并落库：turn 不落库，timed/task/session 写入作用域覆盖，长期偏好写主表。"""
    extracted = RuleBasedMemoryExtractor().extract(text, now=now)
    if not extracted:
        return []

    memory_store = store or MySQLMemoryStore()
    scoped = scope_store or (MemoryScopeStore(in_memory=True) if store is not None else MemoryScopeStore())
    for item in extracted:
        if item.action == MEMORY_ACTION_DELETE:
            if item.key:
                memory_store.delete_preference(item.key, user_id=user_id)
                scoped.delete_by_key(item.key, user_id=user_id)
            elif item.memory_text:
                _delete_matching_memories(memory_store, item.memory_text, user_id)
                scoped.suppress_legacy_memory(user_id=user_id, text=item.memory_text)
            continue

        # 仅本轮生效（turn）的要求绝不写入长期存储，由调用方在本轮上下文中临时生效。
        if item.scope == SCOPE_TURN:
            continue

        # 限时/任务/会话级结构化偏好存入覆盖层，保留底层长期默认值不被破坏。
        if item.key and item.scope in {SCOPE_TIMED, SCOPE_TASK, SCOPE_SESSION}:
            scoped.upsert_entry(
                user_id=user_id,
                scope=item.scope,
                kind=MEMORY_KIND_PREFERENCE,
                key=item.key,
                value=item.value,
                session_id=session_id,
                source="auto",
                source_message=item.source_message or text,
                expires_at=item.expires_at,
            )
            continue

        if item.key:
            memory_store.set_preference(item.key, item.value, user_id=user_id)
            scoped.unsuppress_legacy_memory(user_id=user_id, key=item.key)
            for alias_key, alias_value in item.aliases.items():
                memory_store.set_preference(alias_key, alias_value, user_id=user_id)
        if item.memory_text:
            if item.scope in {SCOPE_TASK, SCOPE_SESSION}:
                scoped.upsert_entry(
                    user_id=user_id,
                    scope=item.scope,
                    kind=MEMORY_KIND_FACT,
                    memory_text=item.memory_text,
                    value=item.memory_text,
                    session_id=session_id,
                    source="auto",
                    source_message=item.source_message or text,
                    expires_at=item.expires_at,
                )
            else:
                memory_store.add_memory(
                    item.memory_text,
                    user_id=user_id,
                    source="auto",
                    expires_at=item.expires_at,
                )
                scoped.unsuppress_legacy_memory(user_id=user_id, text=item.memory_text)
    return extracted


def _classify_scope(text: str, *, now: datetime | None = None) -> tuple[str, datetime | None]:
    """在提取内容前先判定有效范围：turn > timed > task > session > user。"""
    if _TURN_ONLY_RE.search(text):
        return SCOPE_TURN, None

    timed_match = _TIMED_DURATION_RE.search(text)
    if timed_match:
        expiry = _build_expiry(timed_match.group(1), timed_match.group(2), now=now)
        if expiry is not None:
            return SCOPE_TIMED, expiry

    if _TASK_SCOPE_RE.search(text):
        return SCOPE_TASK, None

    if _SESSION_SCOPE_RE.search(text):
        return SCOPE_SESSION, None

    return SCOPE_USER, None


def _preference(
    key: str,
    value: str,
    *,
    scope: str = SCOPE_USER,
    expires_at: datetime | None = None,
    source_message: str = "",
) -> ExtractedMemory:
    return ExtractedMemory(
        key=key,
        value=value.strip(),
        kind=MEMORY_KIND_PREFERENCE,
        scope=scope,
        expires_at=expires_at,
        source_message=source_message,
    )


def _first_match_value(patterns: tuple[re.Pattern[str], ...], text: str) -> str | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return match.group(1).strip()
    return None


def _clean_explicit_memory(value: str) -> str:
    cleaned = value.strip(" ，,。；;：:")
    if not cleaned or len(cleaned) > 300 or _SENSITIVE_RE.search(cleaned):
        return ""
    if cleaned in {"这个", "这件事", "这些", "它", "上面的内容"}:
        return ""
    return cleaned


def _build_expiry(amount: str | None, unit: str | None, *, now: datetime | None = None) -> datetime | None:
    if not amount or not unit:
        return None
    value = int(amount)
    if value <= 0:
        return None
    if unit == "天":
        delta = timedelta(days=value)
    elif unit == "小时":
        delta = timedelta(hours=value)
    else:
        delta = timedelta(minutes=value)
    base = now or datetime.now(timezone.utc)
    if base.tzinfo is not None:
        base = base.astimezone(timezone.utc).replace(tzinfo=None)
    return base + delta


def _delete_matching_memories(store: MySQLMemoryStore, text: str, user_id: str) -> None:
    for record in store.list_memories(user_id=user_id, limit=200):
        if record.memory_text.strip() == text.strip():
            store.delete_memory(record.id, user_id=user_id)


def _deduplicate(items: list[ExtractedMemory]) -> list[ExtractedMemory]:
    result: list[ExtractedMemory] = []
    seen: set[tuple[str | None, str, str, str]] = set()
    for item in items:
        identity = (item.key, item.value, item.memory_text, item.scope)
        if identity not in seen:
            seen.add(identity)
            result.append(item)
    return result
