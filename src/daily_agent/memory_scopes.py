"""作用域分级、限时覆盖与暂停/删除状态管理（零 DDL 扩展层）。

职责（阶段 1.1 · S5）：
1. 在不改动现有 MySQL 表结构的前提下，为偏好与长期事实补充 scope（user/session/task/timed）、
   source_message、expires_at、paused 与替代关系；
2. 读时严格按当前 user_id 隔离，先过滤已删除、已暂停、已过期记录，再按
   turn > task > session > timed > user 的优先级合并生效值；
3. 记录被暂停或已删除的偏好/事实键，避免旧 MySQL 记录或旧摘要将其重新写回上下文。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import threading
from typing import Any
import uuid

from daily_agent.memory_models import MemoryRecord, Preference
from daily_agent.paths import AppPaths

SCOPE_TURN = "turn"
SCOPE_TASK = "task"
SCOPE_SESSION = "session"
SCOPE_TIMED = "timed"
SCOPE_USER = "user"

PERSISTENT_SCOPES = frozenset({SCOPE_USER, SCOPE_TIMED, SCOPE_SESSION, SCOPE_TASK})
SCOPE_PRECEDENCE = {
    SCOPE_USER: 1,
    SCOPE_TIMED: 2,
    SCOPE_SESSION: 3,
    SCOPE_TASK: 4,
    SCOPE_TURN: 5,
}


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _utc_now(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _utc_now(parsed)


def _to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _utc_now(value).isoformat()


@dataclass(frozen=True)
class ScopedMemoryEntry:
    """带作用域、来源、有效期与暂停状态的记忆条目。"""

    id: str
    user_id: str
    scope: str
    kind: str  # preference | fact | constraint
    key: str | None
    value: str
    memory_text: str
    session_id: str | None = None
    source: str = "auto"
    source_message: str = ""
    paused: bool = False
    expires_at: str | None = None
    replaces_key: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def is_expired(self, now: datetime | None = None) -> bool:
        exp = _parse_iso(self.expires_at)
        if exp is None:
            return False
        return exp <= _utc_now(now)

    def to_public_dict(self, *, now: datetime | None = None) -> dict[str, Any]:
        expired = self.is_expired(now=now)
        status = "expired" if expired else ("paused" if self.paused else "active")
        return {
            "id": self.id,
            "scope": self.scope,
            "kind": self.kind,
            "key": self.key,
            "value": self.value,
            "memory_text": self.memory_text or (f"{self.key}: {self.value}" if self.key else self.value),
            "session_id": self.session_id,
            "source": self.source,
            "source_message": self.source_message,
            "paused": self.paused,
            "expired": expired,
            "status": status,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class MemoryScopeStore:
    """按 user_id 隔离存储作用域记忆、限时覆盖与暂停/抑制列表。"""

    def __init__(self, root: Path | None = None, *, in_memory: bool = False) -> None:
        self._in_memory = bool(in_memory)
        self.root = (root or (AppPaths.discover().data_dir / "memory_scopes")).resolve()
        self._memory_states: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    def upsert_entry(
        self,
        *,
        user_id: str,
        scope: str,
        kind: str,
        key: str | None = None,
        value: str = "",
        memory_text: str = "",
        session_id: str | None = None,
        source: str = "auto",
        source_message: str = "",
        expires_at: datetime | str | None = None,
        paused: bool = False,
    ) -> ScopedMemoryEntry:
        norm_scope = scope if scope in PERSISTENT_SCOPES else SCOPE_USER
        norm_kind = kind if kind in {"preference", "fact", "constraint"} else "fact"
        norm_key = key.strip() if isinstance(key, str) and key.strip() else None
        norm_val = str(value or "").strip()
        norm_text = str(memory_text or "").strip()
        if not norm_val and norm_text:
            norm_val = norm_text
        if not norm_text and norm_key and norm_val:
            norm_text = f"{norm_key}={norm_val}"
        if not norm_val and not norm_text:
            raise ValueError("记忆内容不能为空。")

        now_iso = _to_iso(_utc_now()) or ""
        exp_iso = _to_iso(_parse_iso(expires_at)) if expires_at is not None else None
        norm_session = session_id if norm_scope in {SCOPE_SESSION, SCOPE_TASK} else None

        with self._lock:
            state = self._load_user_state(user_id)
            entries = state["entries"]
            # 若同一 user + scope + session + key（或同文本事实）已存在，则原地覆盖更新
            matched_idx: int | None = None
            for idx, item in enumerate(entries):
                if item.scope != norm_scope or item.session_id != norm_session:
                    continue
                if norm_key and item.key == norm_key:
                    matched_idx = idx
                    break
                if not norm_key and not item.key and item.memory_text.strip() == norm_text:
                    matched_idx = idx
                    break

            if matched_idx is not None:
                prev = entries[matched_idx]
                updated = replace(
                    prev,
                    kind=norm_kind,
                    value=norm_val,
                    memory_text=norm_text,
                    source=source or prev.source,
                    source_message=source_message or prev.source_message,
                    paused=paused,
                    expires_at=exp_iso,
                    updated_at=now_iso,
                )
                entries[matched_idx] = updated
                entry = updated
            else:
                entry = ScopedMemoryEntry(
                    id=f"mem-{uuid.uuid4().hex[:16]}",
                    user_id=user_id,
                    scope=norm_scope,
                    kind=norm_kind,
                    key=norm_key,
                    value=norm_val,
                    memory_text=norm_text,
                    session_id=norm_session,
                    source=source or "auto",
                    source_message=str(source_message or "")[:240],
                    paused=bool(paused),
                    expires_at=exp_iso,
                    replaces_key=norm_key if norm_scope in {SCOPE_TIMED, SCOPE_SESSION, SCOPE_TASK} else None,
                    created_at=now_iso,
                    updated_at=now_iso,
                )
                entries.insert(0, entry)

            # 重新写入同键/同文本时解除抑制
            if norm_key:
                state["suppressed_keys"].discard(norm_key)
            if norm_text:
                state["suppressed_texts"].discard(norm_text)
            self._save_user_state(user_id, state)
            return entry

    def list_entries(
        self,
        user_id: str,
        *,
        scope: str | None = None,
        session_id: str | None = None,
        include_paused: bool = False,
        include_expired: bool = False,
        now: datetime | None = None,
    ) -> list[ScopedMemoryEntry]:
        with self._lock:
            state = self._load_user_state(user_id)
            result: list[ScopedMemoryEntry] = []
            for entry in state["entries"]:
                if entry.user_id != user_id:
                    continue
                if scope and entry.scope != scope:
                    continue
                if entry.scope in {SCOPE_SESSION, SCOPE_TASK} and session_id is not None:
                    if entry.session_id != session_id:
                        continue
                if not include_paused and entry.paused:
                    continue
                if not include_expired and entry.is_expired(now=now):
                    continue
                result.append(entry)
            return result

    def get_entry(self, entry_id: str, *, user_id: str) -> ScopedMemoryEntry | None:
        with self._lock:
            state = self._load_user_state(user_id)
            for entry in state["entries"]:
                if entry.id == entry_id and entry.user_id == user_id:
                    return entry
            return None

    def update_entry(
        self,
        entry_id: str,
        *,
        user_id: str,
        value: str | None = None,
        memory_text: str | None = None,
        scope: str | None = None,
        expires_at: datetime | str | None = ...,  # type: ignore[assignment]
        paused: bool | None = None,
    ) -> ScopedMemoryEntry | None:
        with self._lock:
            state = self._load_user_state(user_id)
            for idx, entry in enumerate(state["entries"]):
                if entry.id != entry_id or entry.user_id != user_id:
                    continue
                new_val = entry.value if value is None else str(value).strip()
                new_text = entry.memory_text if memory_text is None else str(memory_text).strip()
                if entry.key and value is not None and memory_text is None:
                    new_text = f"{entry.key}={new_val}"
                elif not entry.key and memory_text is not None and value is None:
                    new_val = new_text
                new_scope = entry.scope if scope is None else (scope if scope in PERSISTENT_SCOPES else entry.scope)
                new_exp = entry.expires_at if expires_at is ... else (_to_iso(_parse_iso(expires_at)) if expires_at else None)
                new_paused = entry.paused if paused is None else bool(paused)
                updated = replace(
                    entry,
                    value=new_val,
                    memory_text=new_text,
                    scope=new_scope,
                    expires_at=new_exp,
                    paused=new_paused,
                    updated_at=_to_iso(_utc_now()) or entry.updated_at,
                )
                state["entries"][idx] = updated
                self._save_user_state(user_id, state)
                return updated
            return None

    def set_paused(self, entry_id: str, *, user_id: str, paused: bool) -> ScopedMemoryEntry | None:
        return self.update_entry(entry_id, user_id=user_id, paused=paused)

    def delete_entry(self, entry_id: str, *, user_id: str) -> ScopedMemoryEntry | None:
        with self._lock:
            state = self._load_user_state(user_id)
            removed: ScopedMemoryEntry | None = None
            kept: list[ScopedMemoryEntry] = []
            for entry in state["entries"]:
                if entry.id == entry_id and entry.user_id == user_id:
                    removed = entry
                else:
                    kept.append(entry)
            if removed is None:
                return None
            state["entries"] = kept
            if removed.key and removed.scope == SCOPE_USER:
                state["suppressed_keys"].add(removed.key)
            if removed.memory_text:
                state["suppressed_texts"].add(removed.memory_text)
            self._save_user_state(user_id, state)
            return removed

    def delete_by_key(self, key: str, *, user_id: str) -> int:
        with self._lock:
            state = self._load_user_state(user_id)
            before = len(state["entries"])
            state["entries"] = [e for e in state["entries"] if e.key != key]
            state["suppressed_keys"].add(key)
            self._save_user_state(user_id, state)
            return before - len(state["entries"])

    def suppress_legacy_memory(self, *, user_id: str, key: str | None = None, text: str | None = None) -> None:
        with self._lock:
            state = self._load_user_state(user_id)
            if key:
                state["suppressed_keys"].add(key.strip())
            if text:
                state["suppressed_texts"].add(text.strip())
            self._save_user_state(user_id, state)

    def unsuppress_legacy_memory(self, *, user_id: str, key: str | None = None, text: str | None = None) -> None:
        with self._lock:
            state = self._load_user_state(user_id)
            if key:
                state["suppressed_keys"].discard(key.strip())
            if text:
                state["suppressed_texts"].discard(text.strip())
            self._save_user_state(user_id, state)

    def suppressed_snapshot(self, user_id: str) -> tuple[set[str], set[str]]:
        with self._lock:
            state = self._load_user_state(user_id)
            paused_keys = {e.key for e in state["entries"] if e.paused and e.key and e.scope == SCOPE_USER}
            paused_texts = {e.memory_text for e in state["entries"] if e.paused and e.memory_text}
            return (
                set(state["suppressed_keys"]) | paused_keys,
                set(state["suppressed_texts"]) | paused_texts,
            )

    def resolve_effective_preferences(
        self,
        *,
        user_id: str,
        base_preferences: list[Preference],
        session_id: str | None = None,
        turn_overrides: list[Any] | None = None,
        now: datetime | None = None,
    ) -> tuple[list[Preference], list[dict[str, Any]]]:
        """按 turn > task > session > timed > user 合并生效偏好，排除暂停与过期项。"""
        suppressed_keys, _ = self.suppressed_snapshot(user_id)
        # (priority, preference, metadata)
        winners: dict[str, tuple[int, Preference, dict[str, Any]]] = {}

        for pref in base_preferences:
            if pref.key in suppressed_keys:
                continue
            winners[pref.key] = (
                SCOPE_PRECEDENCE[SCOPE_USER],
                pref,
                {
                    "id": f"pref:{pref.key}",
                    "kind": "preference",
                    "scope": SCOPE_USER,
                    "key": pref.key,
                    "value": pref.value,
                    "reason": "长期用户偏好",
                },
            )

        active_entries = self.list_entries(
            user_id=user_id,
            session_id=session_id,
            include_paused=False,
            include_expired=False,
            now=now,
        )
        for entry in active_entries:
            if entry.kind != "preference" or not entry.key:
                continue
            priority = SCOPE_PRECEDENCE.get(entry.scope, 1)
            prev = winners.get(entry.key)
            if prev is None or priority >= prev[0]:
                reason = {
                    SCOPE_TIMED: f"限时覆盖（有效期至 {entry.expires_at or '未设'}）",
                    SCOPE_SESSION: "当前会话约束",
                    SCOPE_TASK: "当前任务约束",
                    SCOPE_USER: "长期用户偏好",
                }.get(entry.scope, "作用域偏好")
                winners[entry.key] = (
                    priority,
                    Preference(key=entry.key, value=entry.value, updated_at=_parse_iso(entry.updated_at)),
                    {
                        "id": entry.id,
                        "kind": "preference",
                        "scope": entry.scope,
                        "key": entry.key,
                        "value": entry.value,
                        "expires_at": entry.expires_at,
                        "source_message": entry.source_message,
                        "reason": reason,
                    },
                )

        for override in turn_overrides or []:
            key = getattr(override, "key", None)
            val = getattr(override, "value", "")
            scope = getattr(override, "scope", SCOPE_TURN)
            if not key or not val:
                continue
            priority = SCOPE_PRECEDENCE.get(scope, SCOPE_PRECEDENCE[SCOPE_TURN])
            winners[key] = (
                priority,
                Preference(key=key, value=val),
                {
                    "id": f"turn:{key}",
                    "kind": "preference",
                    "scope": SCOPE_TURN,
                    "key": key,
                    "value": val,
                    "reason": "仅本轮生效（不写入长期偏好）",
                },
            )

        ordered_keys = sorted(winners.keys())
        return (
            [winners[k][1] for k in ordered_keys],
            [winners[k][2] for k in ordered_keys],
        )

    def active_fact_records(
        self,
        *,
        user_id: str,
        session_id: str | None = None,
        now: datetime | None = None,
    ) -> list[MemoryRecord]:
        entries = self.list_entries(
            user_id=user_id,
            session_id=session_id,
            include_paused=False,
            include_expired=False,
            now=now,
        )
        records: list[MemoryRecord] = []
        for idx, entry in enumerate(entries, start=1):
            if entry.kind == "preference" and entry.key:
                continue
            records.append(
                MemoryRecord(
                    id=-idx,
                    memory_text=entry.memory_text,
                    source=f"{entry.scope}:{entry.source}",
                    created_at=_parse_iso(entry.created_at),
                    expires_at=_parse_iso(entry.expires_at),
                )
            )
        return records

    def _user_file(self, user_id: str) -> Path:
        digest = hashlib.sha256(str(user_id or "default").encode("utf-8")).hexdigest()[:24]
        return self.root / f"{digest}.json"

    def _load_user_state(self, user_id: str) -> dict[str, Any]:
        if self._in_memory:
            return self._memory_states.setdefault(
                user_id,
                {"entries": [], "suppressed_keys": set(), "suppressed_texts": set()},
            )
        path = self._user_file(user_id)
        if not path.is_file():
            return {"entries": [], "suppressed_keys": set(), "suppressed_texts": set()}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"entries": [], "suppressed_keys": set(), "suppressed_texts": set()}
        entries: list[ScopedMemoryEntry] = []
        for item in raw.get("entries") or []:
            try:
                entries.append(ScopedMemoryEntry(**item))
            except TypeError:
                continue
        return {
            "entries": entries,
            "suppressed_keys": set(raw.get("suppressed_keys") or []),
            "suppressed_texts": set(raw.get("suppressed_texts") or []),
        }

    def _save_user_state(self, user_id: str, state: dict[str, Any]) -> None:
        if self._in_memory:
            self._memory_states[user_id] = state
            return
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._user_file(user_id)
        payload = {
            "user_id": user_id,
            "entries": [asdict(e) for e in state["entries"]],
            "suppressed_keys": sorted(state["suppressed_keys"]),
            "suppressed_texts": sorted(state["suppressed_texts"]),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
