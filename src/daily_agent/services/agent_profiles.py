"""Phase E · 智能体角色模板与版本化配置管理（Agent Profiles）。

提供首批 6 个内置角色（coordinator / document / data / code / research / review），
支持管理员复制、修改模型引用与允许工具、启停、版本回滚及受控试运行。
安全约束：
- 只引用已登记模型名称，不保存明文密钥；
- 禁止任意 Python 代码、主机绝对路径、未登记外部地址或未授权工具；
- 任务启动时绑定配置 revision，后续修改只影响新任务，停用或撤权立即阻断下一次调用。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import re
import threading
from typing import Any, Iterator
import uuid

from daily_agent.paths import AppPaths


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


SAFE_READONLY_TOOLS = frozenset(
    {
        "attachment_outline",
        "attachment_read",
        "attachment_aggregate",
        "code_list",
        "code_read",
        "project_search",
        "web_search",
        "evidence_lookup",
    }
)

FORBIDDEN_TOOL_TOKENS = frozenset(
    {
        "shell",
        "bash",
        "exec",
        "eval",
        "python_exec",
        "terminal",
        "write_file",
        "delete_file",
        "git_push",
        "http_raw",
    }
)


class AgentProfileError(ValueError):
    """角色配置非法或不可执行。"""


class AgentProfileConflictError(AgentProfileError):
    """配置版本冲突或重名。"""


class AgentProfileNotFoundError(AgentProfileError):
    """未找到角色配置。"""


@dataclass
class AgentProfileLimits:
    max_tool_calls: int = 8
    max_turns: int = 6
    max_duration_seconds: int = 90
    max_output_chars: int = 6000

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "AgentProfileLimits":
        data = raw or {}
        return cls(
            max_tool_calls=max(1, min(30, int(data.get("max_tool_calls", 8)))),
            max_turns=max(1, min(15, int(data.get("max_turns", 6)))),
            max_duration_seconds=max(10, min(600, int(data.get("max_duration_seconds", 90)))),
            max_output_chars=max(500, min(20000, int(data.get("max_output_chars", 6000)))),
        )


@dataclass
class AgentProfileRevisionSnapshot:
    revision: int
    name: str
    role: str
    description: str
    model_ref: str
    allowed_tools: list[str]
    allowed_skills: list[str]
    limits: dict[str, Any]
    output_contract: str
    enabled: bool
    delegatable: bool
    updated_by: str
    updated_at: str
    change_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AgentProfileRevisionSnapshot":
        return cls(
            revision=int(raw.get("revision") or 1),
            name=str(raw.get("name") or ""),
            role=str(raw.get("role") or "document"),
            description=str(raw.get("description") or ""),
            model_ref=str(raw.get("model_ref") or "default"),
            allowed_tools=list(raw.get("allowed_tools") or []),
            allowed_skills=list(raw.get("allowed_skills") or []),
            limits=dict(raw.get("limits") or {}),
            output_contract=str(raw.get("output_contract") or "member_findings_v1"),
            enabled=bool(raw.get("enabled", True)),
            delegatable=bool(raw.get("delegatable", True)),
            updated_by=str(raw.get("updated_by") or "system"),
            updated_at=str(raw.get("updated_at") or _utc_now()),
            change_note=str(raw.get("change_note") or ""),
        )


@dataclass
class AgentProfile:
    profile_id: str
    revision: int
    name: str
    role: str  # coordinator | document | data | code | research | review
    description: str
    model_ref: str = "default"
    allowed_tools: list[str] = field(default_factory=list)
    allowed_skills: list[str] = field(default_factory=list)
    limits: AgentProfileLimits = field(default_factory=AgentProfileLimits)
    output_contract: str = "member_findings_v1"
    enabled: bool = True
    delegatable: bool = True
    builtin: bool = False
    updated_by: str = "system"
    updated_at: str = field(default_factory=_utc_now)
    history: list[AgentProfileRevisionSnapshot] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "revision": self.revision,
            "name": self.name,
            "role": self.role,
            "description": self.description,
            "model_ref": self.model_ref,
            "allowed_tools": list(self.allowed_tools),
            "allowed_skills": list(self.allowed_skills),
            "limits": self.limits.to_dict(),
            "output_contract": self.output_contract,
            "enabled": self.enabled,
            "delegatable": self.delegatable,
            "builtin": self.builtin,
            "updated_by": self.updated_by,
            "updated_at": self.updated_at,
            "history": [h.to_dict() for h in self.history],
        }

    def to_public_summary(self, *, is_admin: bool = False) -> dict[str, Any]:
        base = {
            "profile_id": self.profile_id,
            "revision": self.revision,
            "name": self.name,
            "role": self.role,
            "description": self.description,
            "model_ref": self.model_ref,
            "allowed_tools": list(self.allowed_tools),
            "allowed_skills": list(self.allowed_skills),
            "limits": self.limits.to_dict(),
            "output_contract": self.output_contract,
            "enabled": self.enabled,
            "delegatable": self.delegatable,
            "builtin": self.builtin,
            "updated_at": self.updated_at,
        }
        if is_admin:
            base["updated_by"] = self.updated_by
            base["history"] = [h.to_dict() for h in self.history[-10:]]
        return base

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AgentProfile":
        return cls(
            profile_id=str(raw["profile_id"]),
            revision=int(raw.get("revision") or 1),
            name=str(raw["name"]),
            role=str(raw.get("role") or "document"),
            description=str(raw.get("description") or ""),
            model_ref=str(raw.get("model_ref") or "default"),
            allowed_tools=list(raw.get("allowed_tools") or []),
            allowed_skills=list(raw.get("allowed_skills") or []),
            limits=AgentProfileLimits.from_dict(raw.get("limits")),
            output_contract=str(raw.get("output_contract") or "member_findings_v1"),
            enabled=bool(raw.get("enabled", True)),
            delegatable=bool(raw.get("delegatable", True)),
            builtin=bool(raw.get("builtin", False)),
            updated_by=str(raw.get("updated_by") or "system"),
            updated_at=str(raw.get("updated_at") or _utc_now()),
            history=[AgentProfileRevisionSnapshot.from_dict(h) for h in (raw.get("history") or [])],
        )


def _builtin_profiles() -> list[AgentProfile]:
    now = _utc_now()
    specs = [
        AgentProfile(
            profile_id="coordinator",
            revision=1,
            name="主智能体",
            role="coordinator",
            description="理解目标、拆解委派任务、对照双方依据汇总并申请审批，不以自述替代工具证据。",
            model_ref="default",
            allowed_tools=[],
            allowed_skills=[],
            limits=AgentProfileLimits(max_tool_calls=12, max_turns=8, max_duration_seconds=180),
            output_contract="coordinator_summary_v1",
            enabled=True,
            delegatable=False,
            builtin=True,
            updated_at=now,
        ),
        AgentProfile(
            profile_id="document",
            revision=1,
            name="文档核对员",
            role="document",
            description="只读方式读取绑定的 PDF 或表格，先获取目录再按版本分页读取并签发原文依据。",
            model_ref="default",
            allowed_tools=["attachment_outline", "attachment_read"],
            allowed_skills=[],
            limits=AgentProfileLimits(max_tool_calls=8, max_turns=6, max_duration_seconds=90),
            output_contract="member_findings_v1",
            enabled=True,
            delegatable=True,
            builtin=True,
            updated_at=now,
        ),
        AgentProfile(
            profile_id="data",
            revision=1,
            name="数据分析员",
            role="data",
            description="对已授权业务表格进行只读提取、汇总、按主键关联与异常定位。",
            model_ref="default",
            allowed_tools=["attachment_outline", "attachment_read", "attachment_aggregate"],
            allowed_skills=[],
            limits=AgentProfileLimits(max_tool_calls=10, max_turns=6, max_duration_seconds=120),
            output_contract="member_findings_v1",
            enabled=True,
            delegatable=True,
            builtin=True,
            updated_at=now,
        ),
        AgentProfile(
            profile_id="code",
            revision=1,
            name="代码审阅员",
            role="code",
            description="只读列出并读取用户授权目录内的源文件，输出带文件路径与行号的发现。",
            model_ref="default",
            allowed_tools=["code_list", "code_read"],
            allowed_skills=[],
            limits=AgentProfileLimits(max_tool_calls=10, max_turns=6, max_duration_seconds=120),
            output_contract="member_findings_v1",
            enabled=True,
            delegatable=True,
            builtin=True,
            updated_at=now,
        ),
        AgentProfile(
            profile_id="research",
            revision=1,
            name="资料检索员",
            role="research",
            description="从获准的项目资料或已启用检索工具收集可引用来源；未批准外部检索时禁用联网。",
            model_ref="default",
            allowed_tools=["attachment_outline", "attachment_read", "project_search"],
            allowed_skills=[],
            limits=AgentProfileLimits(max_tool_calls=8, max_turns=6, max_duration_seconds=120),
            output_contract="member_findings_v1",
            enabled=True,
            delegatable=True,
            builtin=True,
            updated_at=now,
        ),
        AgentProfile(
            profile_id="review",
            revision=1,
            name="独立审查员",
            role="review",
            description="对照目标与原始证据，指出漏项、数值差异与冲突；无写入和再次委派权限。",
            model_ref="default",
            allowed_tools=["evidence_lookup"],
            allowed_skills=[],
            limits=AgentProfileLimits(max_tool_calls=6, max_turns=4, max_duration_seconds=90),
            output_contract="review_verdict_v1",
            enabled=True,
            delegatable=True,
            builtin=True,
            updated_at=now,
        ),
    ]
    for p in specs:
        p.history = [
            AgentProfileRevisionSnapshot(
                revision=1,
                name=p.name,
                role=p.role,
                description=p.description,
                model_ref=p.model_ref,
                allowed_tools=list(p.allowed_tools),
                allowed_skills=list(p.allowed_skills),
                limits=p.limits.to_dict(),
                output_contract=p.output_contract,
                enabled=p.enabled,
                delegatable=p.delegatable,
                updated_by="system",
                updated_at=now,
                change_note="内置初始版本",
            )
        ]
    return specs


_ALLOWED_ROLES = frozenset({"coordinator", "document", "data", "code", "research", "review"})
_SECRET_PATTERNS = re.compile(r"(sk-[A-Za-z0-9]{12,}|api[_-]?key\s*[:=]|bearer\s+[A-Za-z0-9._-]{12,})", re.I)
_UNSAFE_PATH_OR_CODE = re.compile(r"(/etc/|/Users/|/root/|C:\\|import\s+os|subprocess|__import__|http://|https://)", re.I)


def validate_profile_payload(
    *,
    name: str,
    role: str,
    description: str,
    model_ref: str,
    allowed_tools: list[str],
    allowed_skills: list[str],
) -> None:
    if not name or not name.strip() or len(name.strip()) > 64:
        raise AgentProfileError("角色名称长度需在 1-64 字符之间。")
    if role not in _ALLOWED_ROLES:
        raise AgentProfileError(f"不支持的角色类型：{role}。")
    if not model_ref or not re.fullmatch(r"[A-Za-z0-9._:/-]{1,80}", model_ref.strip()):
        raise AgentProfileError("model_ref 必须为合法的已登记模型标识，禁止包含密钥或外部地址。")
    for text in (name, description, model_ref, *allowed_skills):
        if _SECRET_PATTERNS.search(str(text or "")):
            raise AgentProfileError("角色配置禁止保存明文密钥或鉴权凭据。")
        if _UNSAFE_PATH_OR_CODE.search(str(text or "")):
            raise AgentProfileError("角色配置禁止包含主机路径、外部地址或可执行代码片段。")
    for tool_name in allowed_tools:
        normalized = str(tool_name or "").strip()
        if normalized in FORBIDDEN_TOOL_TOKENS or normalized not in SAFE_READONLY_TOOLS:
            raise AgentProfileError(f"工具 {normalized!r} 不在允许的只读协作工具白名单内。")


class AgentProfileStore:
    """持久化智能体角色配置仓库，支持版本历史、回滚与审计。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or (AppPaths.discover().data_dir / "agent_profiles")).resolve()
        self.data_path = self.root / "profiles.json"
        self.audit_path = self.root / "audit.jsonl"
        self.lock_path = self.root / ".profiles.lock"
        self._thread_lock = threading.RLock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            with open(self.lock_path, "a+", encoding="utf-8") as lock_fp:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)

    def _load_all_unlocked(self) -> dict[str, AgentProfile]:
        builtins = {p.profile_id: p for p in _builtin_profiles()}
        if not self.data_path.is_file():
            self._save_all_unlocked(builtins)
            return builtins
        try:
            raw = json.loads(self.data_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return builtins
        loaded: dict[str, AgentProfile] = {}
        for item in raw.get("items", []):
            try:
                p = AgentProfile.from_dict(item)
                loaded[p.profile_id] = p
            except Exception:
                continue
        for pid, default_profile in builtins.items():
            if pid not in loaded:
                loaded[pid] = default_profile
        return loaded

    def _save_all_unlocked(self, profiles: dict[str, AgentProfile]) -> None:
        tmp = self.data_path.with_suffix(".tmp")
        payload = {"items": [p.to_dict() for p in profiles.values()]}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.data_path)

    def _append_audit_unlocked(self, action: str, profile_id: str, revision: int, actor: str, note: str = "") -> None:
        entry = {
            "timestamp": _utc_now(),
            "action": action,
            "profile_id": profile_id,
            "revision": revision,
            "actor": actor,
            "note": note,
        }
        with self.audit_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def list_profiles(self, *, include_disabled: bool = True) -> list[AgentProfile]:
        with self._locked():
            profiles = list(self._load_all_unlocked().values())
        if not include_disabled:
            profiles = [p for p in profiles if p.enabled]
        return profiles

    def get_profile(self, profile_id: str) -> AgentProfile:
        with self._locked():
            profiles = self._load_all_unlocked()
            prof = profiles.get(profile_id)
            if prof is None:
                raise AgentProfileNotFoundError(f"未找到智能体角色配置：{profile_id}")
            return prof

    def create_profile(
        self,
        *,
        actor: str,
        name: str,
        role: str,
        description: str = "",
        model_ref: str = "default",
        allowed_tools: list[str] | None = None,
        allowed_skills: list[str] | None = None,
        limits: dict[str, Any] | None = None,
        output_contract: str = "member_findings_v1",
        enabled: bool = True,
        delegatable: bool = True,
        profile_id: str | None = None,
        clone_from: str | None = None,
    ) -> AgentProfile:
        with self._locked():
            profiles = self._load_all_unlocked()
            if clone_from:
                src = profiles.get(clone_from)
                if src is None:
                    raise AgentProfileNotFoundError(f"复制来源不存在：{clone_from}")
                role = role or src.role
                description = description or src.description
                model_ref = model_ref or src.model_ref
                if allowed_tools is None:
                    allowed_tools = list(src.allowed_tools)
                if allowed_skills is None:
                    allowed_skills = list(src.allowed_skills)
                if limits is None:
                    limits = src.limits.to_dict()
                output_contract = output_contract or src.output_contract

            tools = list(dict.fromkeys(allowed_tools or []))
            skills = list(dict.fromkeys(allowed_skills or []))
            validate_profile_payload(
                name=name,
                role=role,
                description=description,
                model_ref=model_ref,
                allowed_tools=tools,
                allowed_skills=skills,
            )
            pid = (profile_id or f"{role}-{uuid.uuid4().hex[:8]}").strip()
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,48}", pid):
                raise AgentProfileError("profile_id 仅允许小写字母、数字、连字符和下划线。")
            if pid in profiles:
                raise AgentProfileConflictError(f"角色配置编号已存在：{pid}")

            now = _utc_now()
            parsed_limits = AgentProfileLimits.from_dict(limits)
            snap = AgentProfileRevisionSnapshot(
                revision=1,
                name=name.strip(),
                role=role,
                description=description.strip(),
                model_ref=model_ref.strip(),
                allowed_tools=tools,
                allowed_skills=skills,
                limits=parsed_limits.to_dict(),
                output_contract=output_contract.strip() or "member_findings_v1",
                enabled=bool(enabled),
                delegatable=bool(delegatable) and role != "coordinator",
                updated_by=actor,
                updated_at=now,
                change_note=f"复制自 {clone_from}" if clone_from else "新建角色配置",
            )
            prof = AgentProfile(
                profile_id=pid,
                revision=1,
                name=snap.name,
                role=snap.role,
                description=snap.description,
                model_ref=snap.model_ref,
                allowed_tools=list(snap.allowed_tools),
                allowed_skills=list(snap.allowed_skills),
                limits=parsed_limits,
                output_contract=snap.output_contract,
                enabled=snap.enabled,
                delegatable=snap.delegatable,
                builtin=False,
                updated_by=actor,
                updated_at=now,
                history=[snap],
            )
            profiles[pid] = prof
            self._save_all_unlocked(profiles)
            self._append_audit_unlocked("create", pid, 1, actor, snap.change_note)
            return prof

    def update_profile(
        self,
        profile_id: str,
        *,
        actor: str,
        expected_revision: int,
        name: str | None = None,
        description: str | None = None,
        model_ref: str | None = None,
        allowed_tools: list[str] | None = None,
        allowed_skills: list[str] | None = None,
        limits: dict[str, Any] | None = None,
        enabled: bool | None = None,
        delegatable: bool | None = None,
        change_note: str = "",
    ) -> AgentProfile:
        with self._locked():
            profiles = self._load_all_unlocked()
            prof = profiles.get(profile_id)
            if prof is None:
                raise AgentProfileNotFoundError(f"未找到智能体角色配置：{profile_id}")
            if prof.revision != expected_revision:
                raise AgentProfileConflictError(
                    f"配置版本已变更（期望 v{expected_revision}，当前 v{prof.revision}），请刷新后重试。"
                )

            next_name = name.strip() if name is not None else prof.name
            next_desc = description.strip() if description is not None else prof.description
            next_model = model_ref.strip() if model_ref is not None else prof.model_ref
            next_tools = list(dict.fromkeys(allowed_tools)) if allowed_tools is not None else list(prof.allowed_tools)
            next_skills = list(dict.fromkeys(allowed_skills)) if allowed_skills is not None else list(prof.allowed_skills)
            next_limits = AgentProfileLimits.from_dict(limits) if limits is not None else prof.limits
            next_enabled = bool(enabled) if enabled is not None else prof.enabled
            next_delegatable = (
                (bool(delegatable) and prof.role != "coordinator")
                if delegatable is not None
                else prof.delegatable
            )

            validate_profile_payload(
                name=next_name,
                role=prof.role,
                description=next_desc,
                model_ref=next_model,
                allowed_tools=next_tools,
                allowed_skills=next_skills,
            )

            now = _utc_now()
            next_rev = prof.revision + 1
            snap = AgentProfileRevisionSnapshot(
                revision=next_rev,
                name=next_name,
                role=prof.role,
                description=next_desc,
                model_ref=next_model,
                allowed_tools=next_tools,
                allowed_skills=next_skills,
                limits=next_limits.to_dict(),
                output_contract=prof.output_contract,
                enabled=next_enabled,
                delegatable=next_delegatable,
                updated_by=actor,
                updated_at=now,
                change_note=change_note.strip() or f"更新至 v{next_rev}",
            )
            prof.revision = next_rev
            prof.name = next_name
            prof.description = next_desc
            prof.model_ref = next_model
            prof.allowed_tools = next_tools
            prof.allowed_skills = next_skills
            prof.limits = next_limits
            prof.enabled = next_enabled
            prof.delegatable = next_delegatable
            prof.updated_by = actor
            prof.updated_at = now
            prof.history.append(snap)
            profiles[profile_id] = prof
            self._save_all_unlocked(profiles)
            self._append_audit_unlocked("update", profile_id, next_rev, actor, snap.change_note)
            return prof

    def rollback_profile(self, profile_id: str, *, target_revision: int, actor: str) -> AgentProfile:
        with self._locked():
            profiles = self._load_all_unlocked()
            prof = profiles.get(profile_id)
            if prof is None:
                raise AgentProfileNotFoundError(f"未找到智能体角色配置：{profile_id}")
            target = next((h for h in prof.history if h.revision == target_revision), None)
            if target is None:
                raise AgentProfileError(f"未找到历史版本 v{target_revision}")
            now = _utc_now()
            next_rev = prof.revision + 1
            snap = AgentProfileRevisionSnapshot(
                revision=next_rev,
                name=target.name,
                role=prof.role,
                description=target.description,
                model_ref=target.model_ref,
                allowed_tools=list(target.allowed_tools),
                allowed_skills=list(target.allowed_skills),
                limits=dict(target.limits),
                output_contract=target.output_contract,
                enabled=target.enabled,
                delegatable=target.delegatable,
                updated_by=actor,
                updated_at=now,
                change_note=f"回滚至 v{target_revision}",
            )
            prof.revision = next_rev
            prof.name = snap.name
            prof.description = snap.description
            prof.model_ref = snap.model_ref
            prof.allowed_tools = list(snap.allowed_tools)
            prof.allowed_skills = list(snap.allowed_skills)
            prof.limits = AgentProfileLimits.from_dict(snap.limits)
            prof.enabled = snap.enabled
            prof.delegatable = snap.delegatable
            prof.updated_by = actor
            prof.updated_at = now
            prof.history.append(snap)
            profiles[profile_id] = prof
            self._save_all_unlocked(profiles)
            self._append_audit_unlocked("rollback", profile_id, next_rev, actor, snap.change_note)
            return prof

    def list_audit_entries(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if not self.audit_path.is_file():
            return []
        lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        out = []
        for line in reversed(lines[-limit:]):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out
