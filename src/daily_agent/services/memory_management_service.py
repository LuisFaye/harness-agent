"""用户记忆管理服务（阶段 1.1 · S5）。

统一聚合 MySQL 长期记忆/偏好与 MemoryScopeStore 的作用域/限时/暂停记录，
提供按作用域筛选、来源查看、编辑、暂停/恢复与删除能力；所有操作严格按当前
登录 user_id 隔离，删除记忆不删除聊天历史原文。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from daily_agent.errors import DailyAgentError
from daily_agent.memory import MySQLMemoryStore
from daily_agent.memory_scopes import (
    MemoryScopeStore,
    PERSISTENT_SCOPES,
    SCOPE_TIMED,
    SCOPE_USER,
)


class MemoryManagementService:
    """面向设置页与 API 的用户记忆管理服务。"""

    def __init__(
        self,
        *,
        store_factory=MySQLMemoryStore,
        scope_store: MemoryScopeStore | None = None,
    ) -> None:
        self.store_factory = store_factory
        self.scope_store = scope_store or MemoryScopeStore()

    def list_memories(
        self,
        *,
        user_id: str,
        scope: str | None = None,
        query: str | None = None,
        include_paused: bool = True,
        include_expired: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        scoped_entries = self.scope_store.list_entries(
            user_id=user_id,
            scope=scope,
            include_paused=include_paused,
            include_expired=include_expired,
            now=now,
        )
        suppressed_keys, suppressed_texts = self.scope_store.suppressed_snapshot(user_id)
        items = [entry.to_public_dict(now=now) for entry in scoped_entries]
        seen_pref_keys = {e.key for e in scoped_entries if e.key and e.scope == SCOPE_USER}
        seen_fact_texts = {e.memory_text.strip() for e in scoped_entries if not e.key}

        # 合并尚未迁移到作用域侧表的 MySQL 既有偏好与长期事实
        mysql_store = self._safe_store()
        if mysql_store is not None:
            if scope in (None, "", SCOPE_USER):
                try:
                    for pref in mysql_store.list_preferences(user_id=user_id):
                        if pref.key in seen_pref_keys or pref.key in suppressed_keys:
                            continue
                        items.append(
                            {
                                "id": f"mysql-pref:{pref.key}",
                                "scope": SCOPE_USER,
                                "kind": "preference",
                                "key": pref.key,
                                "value": pref.value,
                                "memory_text": f"{pref.key}: {pref.value}",
                                "session_id": None,
                                "source": "mysql",
                                "source_message": "",
                                "paused": False,
                                "expired": False,
                                "status": "active",
                                "expires_at": None,
                                "created_at": pref.updated_at.isoformat() if pref.updated_at else "",
                                "updated_at": pref.updated_at.isoformat() if pref.updated_at else "",
                            }
                        )
                except DailyAgentError:
                    pass
            try:
                for rec in mysql_store.list_memories(user_id=user_id, limit=200):
                    text = rec.memory_text.strip()
                    if text in seen_fact_texts or text in suppressed_texts:
                        continue
                    rec_scope = SCOPE_TIMED if rec.expires_at is not None else SCOPE_USER
                    if scope and rec_scope != scope:
                        continue
                    items.append(
                        {
                            "id": f"mysql-mem:{rec.id}",
                            "scope": rec_scope,
                            "kind": "fact",
                            "key": None,
                            "value": text,
                            "memory_text": text,
                            "session_id": None,
                            "source": rec.source,
                            "source_message": "",
                            "paused": False,
                            "expired": False,
                            "status": "active",
                            "expires_at": rec.expires_at.isoformat() if rec.expires_at else None,
                            "created_at": rec.created_at.isoformat() if rec.created_at else "",
                            "updated_at": rec.created_at.isoformat() if rec.created_at else "",
                        }
                    )
            except DailyAgentError:
                pass

        if query and query.strip():
            kw = query.strip().lower()
            items = [
                item
                for item in items
                if kw in str(item.get("memory_text") or "").lower()
                or kw in str(item.get("key") or "").lower()
                or kw in str(item.get("value") or "").lower()
                or kw in str(item.get("source_message") or "").lower()
            ]

        summary = {
            "total": len(items),
            "active": sum(1 for item in items if item.get("status") == "active"),
            "paused": sum(1 for item in items if item.get("status") == "paused"),
            "timed": sum(1 for item in items if item.get("scope") == SCOPE_TIMED),
        }
        return {
            "items": items,
            "summary": summary,
            "notice": "删除或暂停记忆仅停止后续对话注入，不会删除历史聊天原文。",
        }

    def create_memory(
        self,
        *,
        user_id: str,
        kind: str = "fact",
        scope: str = SCOPE_USER,
        key: str | None = None,
        value: str = "",
        memory_text: str = "",
        session_id: str | None = None,
        expires_in_days: int | None = None,
        source_message: str = "",
    ) -> dict[str, Any]:
        norm_scope = scope if scope in PERSISTENT_SCOPES else SCOPE_USER
        expires_at = None
        if expires_in_days is not None and int(expires_in_days) > 0:
            expires_at = datetime.now(timezone.utc) + timedelta(days=int(expires_in_days))
            norm_scope = SCOPE_TIMED
        entry = self.scope_store.upsert_entry(
            user_id=user_id,
            scope=norm_scope,
            kind=kind,
            key=key,
            value=value,
            memory_text=memory_text,
            session_id=session_id,
            source="manual",
            source_message=source_message or "用户在设置页手动添加",
            expires_at=expires_at,
        )
        # 同步长期偏好/事实时若 MySQL 可用则双写保持兼容
        mysql_store = self._safe_store()
        if mysql_store is not None and norm_scope == SCOPE_USER:
            try:
                if entry.kind == "preference" and entry.key:
                    mysql_store.set_preference(entry.key, entry.value, user_id=user_id)
                elif entry.memory_text:
                    mysql_store.add_memory(entry.memory_text, user_id=user_id, source="manual")
            except DailyAgentError:
                pass
        return entry.to_public_dict()

    def update_memory(
        self,
        *,
        user_id: str,
        memory_id: str,
        value: str | None = None,
        memory_text: str | None = None,
        scope: str | None = None,
        expires_in_days: int | None = None,
    ) -> dict[str, Any] | None:
        expires_arg: Any = ...
        if expires_in_days is not None:
            expires_arg = (
                datetime.now(timezone.utc) + timedelta(days=int(expires_in_days))
                if int(expires_in_days) > 0
                else None
            )
        if memory_id.startswith("mysql-pref:"):
            key = memory_id.split(":", 1)[1]
            new_val = str(value if value is not None else memory_text or "").strip()
            if not new_val:
                raise ValueError("偏好值不能为空。")
            entry = self.scope_store.upsert_entry(
                user_id=user_id,
                scope=scope or SCOPE_USER,
                kind="preference",
                key=key,
                value=new_val,
                source="manual",
                expires_at=None if expires_arg is ... else expires_arg,
            )
            mysql_store = self._safe_store()
            if mysql_store is not None and entry.scope == SCOPE_USER:
                try:
                    mysql_store.set_preference(key, new_val, user_id=user_id)
                except DailyAgentError:
                    pass
            return entry.to_public_dict()

        if memory_id.startswith("mysql-mem:"):
            raw_id = int(memory_id.split(":", 1)[1])
            new_text = str(memory_text if memory_text is not None else value or "").strip()
            if not new_text:
                raise ValueError("记忆内容不能为空。")
            mysql_store = self._safe_store()
            if mysql_store is not None:
                try:
                    mysql_store.delete_memory(raw_id, user_id=user_id)
                except DailyAgentError:
                    pass
            entry = self.scope_store.upsert_entry(
                user_id=user_id,
                scope=scope or SCOPE_USER,
                kind="fact",
                memory_text=new_text,
                value=new_text,
                source="manual",
                expires_at=None if expires_arg is ... else expires_arg,
            )
            return entry.to_public_dict()

        updated = self.scope_store.update_entry(
            memory_id,
            user_id=user_id,
            value=value,
            memory_text=memory_text,
            scope=scope,
            expires_at=expires_arg,
        )
        if updated is None:
            return None
        mysql_store = self._safe_store()
        if mysql_store is not None and updated.scope == SCOPE_USER and updated.key:
            try:
                mysql_store.set_preference(updated.key, updated.value, user_id=user_id)
            except DailyAgentError:
                pass
        return updated.to_public_dict()

    def set_paused(self, *, user_id: str, memory_id: str, paused: bool) -> dict[str, Any] | None:
        if memory_id.startswith("mysql-pref:"):
            key = memory_id.split(":", 1)[1]
            mysql_store = self._safe_store()
            pref_val = ""
            if mysql_store is not None:
                try:
                    matched = next((p for p in mysql_store.list_preferences(user_id=user_id) if p.key == key), None)
                    pref_val = matched.value if matched else ""
                except DailyAgentError:
                    pref_val = ""
            if not pref_val:
                return None
            entry = self.scope_store.upsert_entry(
                user_id=user_id,
                scope=SCOPE_USER,
                kind="preference",
                key=key,
                value=pref_val,
                source="mysql",
                paused=paused,
            )
            return entry.to_public_dict()

        if memory_id.startswith("mysql-mem:"):
            raw_id = int(memory_id.split(":", 1)[1])
            mysql_store = self._safe_store()
            rec = None
            if mysql_store is not None:
                try:
                    rec = next((m for m in mysql_store.list_memories(user_id=user_id, limit=200) if m.id == raw_id), None)
                except DailyAgentError:
                    rec = None
            if rec is None:
                return None
            entry = self.scope_store.upsert_entry(
                user_id=user_id,
                scope=SCOPE_TIMED if rec.expires_at else SCOPE_USER,
                kind="fact",
                memory_text=rec.memory_text,
                value=rec.memory_text,
                source=rec.source,
                expires_at=rec.expires_at,
                paused=paused,
            )
            return entry.to_public_dict()

        updated = self.scope_store.set_paused(memory_id, user_id=user_id, paused=paused)
        return updated.to_public_dict() if updated else None

    def delete_memory(self, *, user_id: str, memory_id: str) -> bool:
        mysql_store = self._safe_store()
        if memory_id.startswith("mysql-pref:"):
            key = memory_id.split(":", 1)[1]
            self.scope_store.delete_by_key(key, user_id=user_id)
            if mysql_store is not None:
                try:
                    return mysql_store.delete_preference(key, user_id=user_id)
                except DailyAgentError:
                    return True
            return True

        if memory_id.startswith("mysql-mem:"):
            raw_id = int(memory_id.split(":", 1)[1])
            if mysql_store is not None:
                try:
                    rec = next((m for m in mysql_store.list_memories(user_id=user_id, limit=200) if m.id == raw_id), None)
                    if rec:
                        self.scope_store.suppress_legacy_memory(user_id=user_id, text=rec.memory_text)
                    return mysql_store.delete_memory(raw_id, user_id=user_id)
                except DailyAgentError:
                    return False
            return False

        removed = self.scope_store.delete_entry(memory_id, user_id=user_id)
        if removed is None:
            return False
        if mysql_store is not None:
            try:
                if removed.key and removed.scope == SCOPE_USER:
                    mysql_store.delete_preference(removed.key, user_id=user_id)
                elif removed.memory_text:
                    for rec in mysql_store.list_memories(user_id=user_id, limit=200):
                        if rec.memory_text.strip() == removed.memory_text.strip():
                            mysql_store.delete_memory(rec.id, user_id=user_id)
            except DailyAgentError:
                pass
        return True

    def _safe_store(self) -> MySQLMemoryStore | None:
        try:
            return self.store_factory()
        except Exception:
            return None
