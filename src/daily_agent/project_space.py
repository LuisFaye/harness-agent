"""阶段 4.1 项目空间、项目规则隔离、版本化资料检索、会话迁移/分支与经验记忆候选（D1、D2）。

权限读取顺序严格遵循：
当前登录用户 -> 项目成员权限 -> 资源授权 -> 当前任务范围。
- 历史会话默认留在“未归类”；迁移前必须先预览关联资料与权限变化；
- 只读分享或复制会话绝不额外授予项目原始文件、规则、记忆或其他会话访问权；
- 会话分支只继承分叉位置之前的可读消息，绝不继承待确认操作；
- 资料删除或撤权后，即使旧索引尚未清理也立即阻止检索命中（D2）。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import re
import threading
from typing import Any, Iterator
import uuid

from daily_agent.paths import AppPaths

UNCATEGORIZED_PROJECT_ID = "uncategorized"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tokenize_query(text: str) -> list[str]:
    lowered = str(text or "").lower()
    latin = re.findall(r"[a-z0-9_]{2,}", lowered)
    cjk_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", lowered)
    tokens = list(latin)
    for chunk in cjk_chunks:
        tokens.append(chunk)
        for i in range(len(chunk) - 1):
            tokens.append(chunk[i : i + 2])
    return list(dict.fromkeys(tokens))


@dataclass
class ProjectDocumentSection:
    location: str  # 例如 "第 3 页" 或 "2.1 结算口径"
    content: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProjectDocumentSection":
        return cls(location=str(raw["location"]), content=str(raw["content"]))


@dataclass
class ProjectDocument:
    doc_id: str
    project_id: str
    title: str
    source: str
    version: int = 1
    content_hash: str = ""
    parse_status: str = "ready"  # pending | ready | failed
    authorized: bool = True
    deleted: bool = False
    auth_scope: str = "project_members"
    sections: list[ProjectDocumentSection] = field(default_factory=list)
    version_history: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "project_id": self.project_id,
            "title": self.title,
            "source": self.source,
            "version": self.version,
            "content_hash": self.content_hash,
            "parse_status": self.parse_status,
            "authorized": self.authorized,
            "deleted": self.deleted,
            "auth_scope": self.auth_scope,
            "sections": [s.to_dict() for s in self.sections],
            "version_history": list(self.version_history),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProjectDocument":
        return cls(
            doc_id=str(raw["doc_id"]),
            project_id=str(raw["project_id"]),
            title=str(raw["title"]),
            source=str(raw["source"]),
            version=int(raw.get("version", 1)),
            content_hash=str(raw.get("content_hash") or ""),
            parse_status=str(raw.get("parse_status") or "ready"),
            authorized=bool(raw.get("authorized", True)),
            deleted=bool(raw.get("deleted", False)),
            auth_scope=str(raw.get("auth_scope") or "project_members"),
            sections=[ProjectDocumentSection.from_dict(s) for s in (raw.get("sections") or [])],
            version_history=list(raw.get("version_history") or []),
            updated_at=str(raw.get("updated_at") or _utc_now_iso()),
        )


@dataclass
class ExperienceMemoryCandidate:
    candidate_id: str
    project_id: str
    task_id: str
    content: str
    applicability: str
    expiry_condition: str
    status: str = "pending_confirmation"  # pending_confirmation | confirmed | rejected
    created_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ExperienceMemoryCandidate":
        return cls(**raw)


@dataclass
class ProjectSpace:
    project_id: str
    owner_user_id: str
    name: str
    description: str = ""
    member_user_ids: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    directories: list[str] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    session_ids: list[str] = field(default_factory=list)
    session_owners: dict[str, str] = field(default_factory=dict)
    documents: list[ProjectDocument] = field(default_factory=list)
    experience_memories: list[ExperienceMemoryCandidate] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)

    def has_member(self, user_id: str) -> bool:
        return user_id == self.owner_user_id or user_id in self.member_user_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "owner_user_id": self.owner_user_id,
            "name": self.name,
            "description": self.description,
            "member_user_ids": list(self.member_user_ids),
            "repos": list(self.repos),
            "directories": list(self.directories),
            "rules": list(self.rules),
            "allowed_tools": list(self.allowed_tools),
            "session_ids": list(self.session_ids),
            "session_owners": dict(self.session_owners),
            "documents": [d.to_dict() for d in self.documents],
            "experience_memories": [m.to_dict() for m in self.experience_memories],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProjectSpace":
        return cls(
            project_id=str(raw["project_id"]),
            owner_user_id=str(raw["owner_user_id"]),
            name=str(raw["name"]),
            description=str(raw.get("description") or ""),
            member_user_ids=list(raw.get("member_user_ids") or []),
            repos=list(raw.get("repos") or []),
            directories=list(raw.get("directories") or []),
            rules=list(raw.get("rules") or []),
            allowed_tools=list(raw.get("allowed_tools") or []),
            session_ids=list(raw.get("session_ids") or []),
            session_owners=dict(raw.get("session_owners") or {}),
            documents=[ProjectDocument.from_dict(d) for d in (raw.get("documents") or [])],
            experience_memories=[ExperienceMemoryCandidate.from_dict(m) for m in (raw.get("experience_memories") or [])],
            created_at=str(raw.get("created_at") or _utc_now_iso()),
            updated_at=str(raw.get("updated_at") or _utc_now_iso()),
        )


class ProjectSpaceError(ValueError):
    """项目空间基础异常。"""


class ProjectAccessDeniedError(PermissionError):
    """用户无权访问目标项目或资源。"""


class ProjectNotFoundError(ProjectSpaceError):
    """项目或资料不存在。"""


class ProjectSpaceStore:
    """零 DDL 持久化项目空间与版本化资料存储。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or (AppPaths.discover().data_dir / "projects")).resolve()
        self.projects_dir = self.root / "items"
        self.shares_path = self.root / "shared_sessions.json"
        self.branches_path = self.root / "session_branches.json"
        self.lock_path = self.root / ".projects.lock"
        self._thread_lock = threading.RLock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            with open(self.lock_path, "a+", encoding="utf-8") as fp:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)

    def create_project(
        self,
        *,
        owner_user_id: str,
        name: str,
        description: str = "",
        rules: list[str] | None = None,
        allowed_tools: list[str] | None = None,
        repos: list[str] | None = None,
        member_user_ids: list[str] | None = None,
    ) -> ProjectSpace:
        proj = ProjectSpace(
            project_id=f"proj-{uuid.uuid4().hex[:12]}",
            owner_user_id=owner_user_id,
            name=name.strip(),
            description=description.strip(),
            member_user_ids=sorted(set(member_user_ids or []) - {owner_user_id}),
            repos=list(repos or []),
            rules=[r.strip() for r in (rules or []) if r.strip()],
            allowed_tools=list(allowed_tools or []),
        )
        with self._locked():
            self._write_project(proj)
            return proj

    def get_project(self, project_id: str, *, user_id: str) -> ProjectSpace:
        with self._locked():
            proj = self._read_project(project_id)
            if proj is None:
                raise ProjectNotFoundError("项目不存在。")
            if not proj.has_member(user_id):
                raise ProjectAccessDeniedError("无权访问该项目空间。")
            return proj

    def list_projects(self, *, user_id: str) -> list[ProjectSpace]:
        with self._locked():
            items: list[ProjectSpace] = []
            for p in self.projects_dir.glob("*.json"):
                proj = self._read_project_path(p)
                if proj is not None and proj.has_member(user_id):
                    items.append(proj)
            items.sort(key=lambda x: x.updated_at, reverse=True)
            return items

    def require_session_access(self, session_id: str, *, user_id: str) -> None:
        """已绑定的会话在成员被移除后不可静默降级为未归类会话。"""
        with self._locked():
            for path in self.projects_dir.glob("*.json"):
                project = self._read_project_path(path)
                if project and project.session_owners.get(session_id) == user_id and not project.has_member(user_id):
                    raise ProjectAccessDeniedError("会话所在项目的访问权限已失效。")

    def get_session_project_id(self, session_id: str, *, user_id: str) -> str:
        """历史会话默认保留在“未归类”（不自动猜项目，4.1.1）。"""
        for proj in self.list_projects(user_id=user_id):
            if session_id in proj.session_ids and proj.session_owners.get(session_id, user_id) == user_id:
                return proj.project_id
        return UNCATEGORIZED_PROJECT_ID

    def preview_session_migration(self, *, user_id: str, session_id: str, target_project_id: str) -> dict[str, Any]:
        """用户主动迁移会话前的权限与资料变化预览（4.1.1）。"""
        target = self.get_project(target_project_id, user_id=user_id)
        current_pid = self.get_session_project_id(session_id, user_id=user_id)
        active_docs = [d for d in target.documents if d.authorized and not d.deleted and d.parse_status == "ready"]
        return {
            "session_id": session_id,
            "from_project_id": current_pid,
            "to_project_id": target.project_id,
            "to_project_name": target.name,
            "will_apply_rules": list(target.rules),
            "will_expose_documents": [{"doc_id": d.doc_id, "title": d.title, "version": d.version} for d in active_docs],
            "allowed_tools": list(target.allowed_tools),
            "requires_confirmation": True,
        }

    def migrate_session(self, *, user_id: str, session_id: str, target_project_id: str) -> ProjectSpace:
        with self._locked():
            target = self._read_project(target_project_id)
            if target is None:
                raise ProjectNotFoundError("目标项目不存在。")
            if not target.has_member(user_id):
                raise ProjectAccessDeniedError("无权将会话迁移至该项目。")
            if target.session_owners.get(session_id, user_id) != user_id:
                raise ProjectAccessDeniedError("项目中已有其他成员的同名会话。")
            # 从旧项目移出
            for p in self.projects_dir.glob("*.json"):
                proj = self._read_project_path(p)
                if proj is not None and proj.project_id != target_project_id and session_id in proj.session_ids:
                    if proj.session_owners.get(session_id, user_id) != user_id:
                        continue
                    if not proj.has_member(user_id):
                        raise ProjectAccessDeniedError("原项目访问权限已失效。")
                    proj.session_owners.pop(session_id, None)
                    proj.session_ids = [sid for sid in proj.session_ids if sid != session_id]
                    proj.updated_at = _utc_now_iso()
                    self._write_project(proj)
            target.session_owners[session_id] = user_id
            if session_id not in target.session_ids:
                target.session_ids.append(session_id)
            target.updated_at = _utc_now_iso()
            self._write_project(target)
            return target

    def ingest_or_update_document(
        self,
        project_id: str,
        *,
        user_id: str,
        title: str,
        source: str,
        sections: list[dict[str, str]],
        doc_id: str | None = None,
        parse_ready: bool = True,
    ) -> ProjectDocument:
        """按内容变化增量解析，修改后仅在新版本就绪时切换（4.1.3，D2）。"""
        sec_objs = [ProjectDocumentSection(location=s["location"], content=s["content"]) for s in sections]
        raw_content = json.dumps([s.to_dict() for s in sec_objs], ensure_ascii=False, sort_keys=True)
        content_hash = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()[:24]

        with self._locked():
            proj = self._read_project(project_id)
            if proj is None:
                raise ProjectNotFoundError("项目不存在。")
            if not proj.has_member(user_id):
                raise ProjectAccessDeniedError("无权向该项目写入资料。")

            existing = next((d for d in proj.documents if doc_id and d.doc_id == doc_id), None)
            if existing is None:
                doc = ProjectDocument(
                    doc_id=doc_id or f"doc-{uuid.uuid4().hex[:12]}",
                    project_id=project_id,
                    title=title.strip(),
                    source=source.strip(),
                    version=1,
                    content_hash=content_hash,
                    parse_status="ready" if parse_ready else "pending",
                    sections=sec_objs if parse_ready else [],
                    version_history=[{"version": 1, "content_hash": content_hash, "updated_at": _utc_now_iso()}],
                )
                proj.documents.append(doc)
            else:
                if existing.content_hash == content_hash and existing.parse_status == "ready":
                    # 内容未变化，避免重复解析
                    return existing
                if not parse_ready:
                    # 新版本尚未就绪，绝不切换破坏正在服役的旧版本
                    return existing
                existing.version += 1
                existing.title = title.strip() or existing.title
                existing.source = source.strip() or existing.source
                existing.content_hash = content_hash
                existing.parse_status = "ready"
                existing.sections = sec_objs
                existing.deleted = False
                existing.updated_at = _utc_now_iso()
                existing.version_history.append(
                    {"version": existing.version, "content_hash": content_hash, "updated_at": existing.updated_at}
                )
                doc = existing

            proj.updated_at = _utc_now_iso()
            self._write_project(proj)
            return doc

    def revoke_or_delete_document(
        self,
        project_id: str,
        doc_id: str,
        *,
        user_id: str,
        revoke: bool = False,
        delete: bool = False,
    ) -> ProjectDocument:
        """撤权或删除来源文件：立即生效，阻止后续检索返回旧内容（D2）。"""
        with self._locked():
            proj = self._read_project(project_id)
            if proj is None:
                raise ProjectNotFoundError("项目不存在。")
            if not proj.has_member(user_id):
                raise ProjectAccessDeniedError("无权管理该项目资料。")
            doc = next((d for d in proj.documents if d.doc_id == doc_id), None)
            if doc is None:
                raise ProjectNotFoundError("资料不存在。")
            if revoke:
                doc.authorized = False
            if delete:
                doc.deleted = True
            doc.updated_at = _utc_now_iso()
            proj.updated_at = _utc_now_iso()
            self._write_project(proj)
            return doc

    def build_project_context(
        self,
        project_id: str,
        *,
        user_id: str,
        query: str,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """严格按项目边界加载规则、授权工具、已确认经验记忆与关键词定位资料（D1/D2）。"""
        proj = self.get_project(project_id, user_id=user_id)
        hits = self.search_knowledge(project_id, user_id=user_id, query=query, top_k=top_k)
        confirmed_memories = [m.to_dict() for m in proj.experience_memories if m.status == "confirmed"]
        return {
            "project_id": proj.project_id,
            "project_name": proj.name,
            "rules": list(proj.rules),
            "allowed_tools": list(proj.allowed_tools),
            "confirmed_experience_memories": confirmed_memories,
            "knowledge_hits": hits,
        }

    def search_knowledge(
        self,
        project_id: str,
        *,
        user_id: str,
        query: str,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """关键词检索 + 章节/页码定位；删除或撤权文档即使残留旧索引也实时过滤为 0 命中（D2）。"""
        proj = self.get_project(project_id, user_id=user_id)
        tokens = _tokenize_query(query)
        scored: list[dict[str, Any]] = []
        for doc in proj.documents:
            # 实时权限与删除门禁
            if doc.deleted or not doc.authorized or doc.parse_status != "ready":
                continue
            for sec in doc.sections:
                haystack = f"{doc.title} {sec.location} {sec.content}".lower()
                matched = [tok for tok in tokens if tok in haystack]
                if not matched:
                    continue
                score = len(matched) + (1.5 if doc.title.lower() in query.lower() else 0.0)
                scored.append(
                    {
                        "doc_id": doc.doc_id,
                        "title": doc.title,
                        "source": doc.source,
                        "version": doc.version,
                        "location": sec.location,
                        "snippet": sec.content[:240],
                        "matched_tokens": matched[:8],
                        "score": round(score, 3),
                    }
                )
        scored.sort(key=lambda x: (-x["score"], -x["version"], x["doc_id"]))
        return scored[: max(1, int(top_k))]

    def create_readonly_session_share(
        self,
        *,
        owner_user_id: str,
        project_id: str,
        session_id: str,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """创建会话只读分享快照：被分享方绝不额外获得所属项目文件、规则、记忆或其他会话权限（D1）。"""
        self.get_project(project_id, user_id=owner_user_id)
        share_id = f"share-{uuid.uuid4().hex[:12]}"
        payload = {
            "share_id": share_id,
            "owner_user_id": owner_user_id,
            "source_session_id": session_id,
            "readonly": True,
            "grants_project_access": False,
            "messages": [{"role": m.get("role"), "content": m.get("content")} for m in messages],
            "created_at": _utc_now_iso(),
        }
        with self._locked():
            shares = self._load_json(self.shares_path, {})
            shares[share_id] = payload
            self._save_json(self.shares_path, shares)
        return payload

    def read_shared_session(self, share_id: str) -> dict[str, Any]:
        with self._locked():
            shares = self._load_json(self.shares_path, {})
            if share_id not in shares:
                raise ProjectNotFoundError("分享链接不存在。")
            return dict(shares[share_id])

    def fork_session_branch(
        self,
        *,
        user_id: str,
        project_id: str | None,
        source_session_id: str,
        messages: list[dict[str, Any]],
        fork_after_index: int,
        pending_confirmations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """创建会话分支：仅继承分叉位置之前的可读内容，绝不继承待确认动作（4.1.5，D1）。"""
        if project_id and project_id != UNCATEGORIZED_PROJECT_ID:
            self.get_project(project_id, user_id=user_id)
        del pending_confirmations  # 显式丢弃原会话中的待确认动作
        inherited = [
            {"role": m.get("role"), "content": m.get("content")}
            for m in messages[: max(0, fork_after_index + 1)]
        ]
        branch = {
            "branch_session_id": f"sess-br-{uuid.uuid4().hex[:10]}",
            "user_id": user_id,
            "project_id": project_id or UNCATEGORIZED_PROJECT_ID,
            "source_session_id": source_session_id,
            "fork_after_index": fork_after_index,
            "messages": inherited,
            "pending_confirmations": [],
            "created_at": _utc_now_iso(),
        }
        with self._locked():
            branches = self._load_json(self.branches_path, {})
            branches[branch["branch_session_id"]] = branch
            self._save_json(self.branches_path, branches)
        return branch

    def propose_experience_memory(
        self,
        project_id: str,
        *,
        user_id: str,
        task_id: str,
        content: str,
        applicability: str,
        expiry_condition: str,
    ) -> ExperienceMemoryCandidate:
        """从已验收任务提取项目经验记忆候选，待用户确认后才生效（4.1.5）。"""
        with self._locked():
            proj = self._read_project(project_id)
            if proj is None:
                raise ProjectNotFoundError("项目不存在。")
            if not proj.has_member(user_id):
                raise ProjectAccessDeniedError("无权写入该项目经验记忆。")
            cand = ExperienceMemoryCandidate(
                candidate_id=f"exp-{uuid.uuid4().hex[:12]}",
                project_id=project_id,
                task_id=task_id,
                content=content.strip(),
                applicability=applicability.strip(),
                expiry_condition=expiry_condition.strip(),
                status="pending_confirmation",
            )
            proj.experience_memories.append(cand)
            proj.updated_at = _utc_now_iso()
            self._write_project(proj)
            return cand

    def confirm_experience_memory(
        self,
        project_id: str,
        candidate_id: str,
        *,
        user_id: str,
        approved: bool,
    ) -> ExperienceMemoryCandidate:
        with self._locked():
            proj = self._read_project(project_id)
            if proj is None:
                raise ProjectNotFoundError("项目不存在。")
            if not proj.has_member(user_id):
                raise ProjectAccessDeniedError("无权操作该项目经验记忆。")
            cand = next((m for m in proj.experience_memories if m.candidate_id == candidate_id), None)
            if cand is None:
                raise ProjectNotFoundError("经验记忆候选不存在。")
            cand.status = "confirmed" if approved else "rejected"
            proj.updated_at = _utc_now_iso()
            self._write_project(proj)
            return cand

    def _project_path(self, project_id: str) -> Path:
        return self.projects_dir / f"{project_id}.json"

    def _write_project(self, proj: ProjectSpace) -> None:
        path = self._project_path(proj.project_id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(proj.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _read_project(self, project_id: str) -> ProjectSpace | None:
        return self._read_project_path(self._project_path(project_id))

    def _read_project_path(self, path: Path) -> ProjectSpace | None:
        if not path.is_file():
            return None
        try:
            return ProjectSpace.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            return None

    def _load_json(self, path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default

    def _save_json(self, path: Path, data: Any) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
