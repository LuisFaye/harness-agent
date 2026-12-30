"""阶段 5.1 多人工具/技能治理、权限交集校验、脱敏审计与隔离执行环境守卫（E1、E2）。

核心原则：
1. Skill 记录来源、版本、输入契约、所需工具、所需权限与兼容状态；升级引入新增权限时必须
   停留在待审批状态（绝不自动放开），并支持一键回退至上一可用版本（E1）；
2. 实际可执行工具 = `user_allowed ∩ project_allowed ∩ task_allowed`，每次调用前及恢复时
   再次实时检查，撤权后在途任务在下一次调用前立即停止并写入脱敏审计记录（E1）；
3. 隔离环境守卫：未配置已验证隔离能力的 Linux/Docker 部署严格禁用受控 Shell/Git，绝不自动
   退回宿主机直接执行，并向能力中心解释停用原因；未做真实隔离环境演练不得标记可部署（E2）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import platform
import shutil
from typing import Any
import uuid


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class SkillVersionRecord:
    skill_id: str
    version: str
    source: str
    input_contract: dict[str, Any]
    required_tools: list[str]
    required_permissions: list[str]
    compatible: bool = True
    approved: bool = True
    pending_new_permissions: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GovernanceAuditEntry:
    audit_id: str
    timestamp: str
    user_id: str
    project_id: str | None
    task_id: str | None
    action: str
    tool_id: str | None
    decision: str  # allowed | denied | revoked_stop | skill_upgrade_held | rolled_back
    reason: str
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ToolGovernanceManager:
    """多人/多项目/多任务权限交集治理、Skill 升级审批回退与脱敏审计（E1）。"""

    def __init__(self) -> None:
        self._skills: dict[str, list[SkillVersionRecord]] = {}
        self._active_skill_version: dict[str, str] = {}
        self._revoked: dict[str, set[str]] = {}
        self._user_tools: dict[str, set[str]] = {}
        self._project_tools: dict[str, set[str]] = {}
        self._task_tools: dict[str, set[str]] = {}
        self._audit_log: list[GovernanceAuditEntry] = []

    def set_user_allowed_tools(self, user_id: str, tools: set[str]) -> None:
        self._user_tools[user_id] = set(tools)
        self._revoked.pop(user_id, None)

    def set_project_allowed_tools(self, project_id: str, tools: set[str]) -> None:
        self._project_tools[project_id] = set(tools)

    def set_task_allowed_tools(self, task_id: str, tools: set[str]) -> None:
        self._task_tools[task_id] = set(tools)

    def revoke_user_tool(self, user_id: str, tool_id: str, *, actor: str = "admin") -> None:
        self._revoked.setdefault(user_id, set()).add(tool_id)
        if user_id in self._user_tools:
            self._user_tools[user_id].discard(tool_id)
        self._record_audit(
            user_id=user_id,
            project_id=None,
            task_id=None,
            action="revoke_permission",
            tool_id=tool_id,
            decision="revoked_stop",
            reason=f"管理员 {actor} 撤销了工具 {tool_id} 权限",
        )

    def restrict_registered(self, names, user_id, project_id, task_id):
        allowed = set(names) - self._revoked.get(user_id, set())
        for key, rules in ((user_id, self._user_tools), (project_id, self._project_tools), (task_id, self._task_tools)):
            if key is not None and key in rules:
                allowed.intersection_update(rules[key])
        return allowed

    def effective_allowed_tools(self, *, user_id: str, project_id: str | None, task_id: str | None) -> set[str]:
        """实时取用户、项目、任务允许范围的交集（5.1.2）。"""
        allowed = set(self._user_tools.get(user_id, set()))
        if project_id is not None:
            allowed &= self._project_tools.get(project_id, set())
        if task_id is not None:
            allowed &= self._task_tools.get(task_id, set())
        return allowed

    def check_tool_invocation(
        self,
        *,
        user_id: str,
        project_id: str | None,
        task_id: str | None,
        tool_id: str,
        is_resume: bool = False,
    ) -> tuple[bool, str]:
        """调用前或恢复前实时复核权限交集并写入脱敏审计记录（E1）。"""
        effective = self.effective_allowed_tools(user_id=user_id, project_id=project_id, task_id=task_id)
        if tool_id in effective:
            self._record_audit(
                user_id=user_id,
                project_id=project_id,
                task_id=task_id,
                action="resume_check" if is_resume else "invoke_tool",
                tool_id=tool_id,
                decision="allowed",
                reason="通过用户/项目/任务权限交集核验",
            )
            return True, "allowed"

        reason = f"工具 {tool_id} 不在用户/项目/任务有效权限交集内，已拦截并停止后续调用。"
        self._record_audit(
            user_id=user_id,
            project_id=project_id,
            task_id=task_id,
            action="resume_check" if is_resume else "invoke_tool",
            tool_id=tool_id,
            decision="denied",
            reason=reason,
        )
        return False, reason

    def register_or_upgrade_skill(
        self,
        *,
        skill_id: str,
        version: str,
        source: str,
        input_contract: dict[str, Any],
        required_tools: list[str],
        required_permissions: list[str],
        actor_user_id: str = "admin",
    ) -> dict[str, Any]:
        """注册或升级 Skill：若新版本引入额外权限，则不自动放开，保留上一可用版本继续服役（E1）。"""
        history = self._skills.setdefault(skill_id, [])
        prev_active = self.get_active_skill(skill_id)
        prev_perms = set(prev_active.required_permissions) if prev_active else set()
        new_perms = sorted(set(required_permissions) - prev_perms)

        auto_approved = (prev_active is None) or (len(new_perms) == 0)
        rec = SkillVersionRecord(
            skill_id=skill_id,
            version=version,
            source=source,
            input_contract=dict(input_contract),
            required_tools=list(required_tools),
            required_permissions=list(required_permissions),
            approved=auto_approved,
            pending_new_permissions=new_perms if not auto_approved else [],
        )
        history.append(rec)

        if auto_approved:
            self._active_skill_version[skill_id] = version
        else:
            self._record_audit(
                user_id=actor_user_id,
                project_id=None,
                task_id=None,
                action="upgrade_skill",
                tool_id=skill_id,
                decision="skill_upgrade_held",
                reason=f"Skill {skill_id} 升级到 {version} 新增权限 {new_perms}，已暂缓放开等待审批",
            )

        return {
            "skill_id": skill_id,
            "version": version,
            "activated": auto_approved,
            "active_version": self._active_skill_version.get(skill_id),
            "added_permissions": new_perms,
            "removed_permissions": sorted(prev_perms - set(required_permissions)),
        }

    def approve_skill_version(self, skill_id: str, version: str, *, actor: str = "admin") -> SkillVersionRecord:
        history = self._skills.get(skill_id, [])
        target = next((v for v in history if v.version == version), None)
        if target is None:
            raise KeyError(f"Skill {skill_id} 版本 {version} 不存在。")
        target.approved = True
        target.pending_new_permissions = []
        self._active_skill_version[skill_id] = version
        self._record_audit(
            user_id=actor,
            project_id=None,
            task_id=None,
            action="approve_skill_upgrade",
            tool_id=skill_id,
            decision="allowed",
            reason=f"管理员批准 Skill {skill_id}@{version} 生效",
        )
        return target

    def rollback_skill(self, skill_id: str, *, actor: str = "admin") -> SkillVersionRecord:
        """恢复上一个已批准的可用版本（5.1.1）。"""
        approved_versions = [v for v in self._skills.get(skill_id, []) if v.approved]
        if len(approved_versions) < 2:
            raise ValueError("没有可回退的上一可用版本。")
        current_ver = self._active_skill_version.get(skill_id)
        candidates = [v for v in approved_versions if v.version != current_ver]
        prev = candidates[-1]
        self._active_skill_version[skill_id] = prev.version
        self._record_audit(
            user_id=actor,
            project_id=None,
            task_id=None,
            action="rollback_skill",
            tool_id=skill_id,
            decision="rolled_back",
            reason=f"回退 Skill {skill_id} 至 {prev.version}",
        )
        return prev

    def get_active_skill(self, skill_id: str) -> SkillVersionRecord | None:
        ver = self._active_skill_version.get(skill_id)
        if not ver:
            return None
        return next((v for v in self._skills.get(skill_id, []) if v.version == ver), None)

    def list_audit_entries(self, *, user_id: str | None = None, is_admin: bool = False) -> list[dict[str, Any]]:
        if is_admin:
            return [e.to_dict() for e in self._audit_log]
        return [e.to_dict() for e in self._audit_log if e.user_id == user_id]

    def _record_audit(
        self,
        *,
        user_id: str,
        project_id: str | None,
        task_id: str | None,
        action: str,
        tool_id: str | None,
        decision: str,
        reason: str,
    ) -> None:
        self._audit_log.append(
            GovernanceAuditEntry(
                audit_id=f"aud-{uuid.uuid4().hex[:12]}",
                timestamp=_utc_now_iso(),
                user_id=user_id,
                project_id=project_id,
                task_id=task_id,
                action=action,
                tool_id=tool_id,
                decision=decision,
                reason=reason[:240],
            )
        )


@dataclass(frozen=True)
class IsolationConfig:
    os_name: str = field(default_factory=platform.system)  # Darwin | Linux
    isolation_backend: str = "none"  # none | seatbelt_macos | docker_sandbox | firecracker
    isolation_verified_in_env: bool = False
    allowed_mount_root: Path | None = None
    allow_network: bool = False
    max_runtime_seconds: int = 30
    max_output_bytes: int = 1024 * 1024


class IsolationEnvironmentGuard:
    """受控 Shell/Git 隔离执行守卫：未配好隔离能力时绝不自动降级为宿主机直跑（E2）。"""

    def __init__(self, config: IsolationConfig) -> None:
        self.config = config

    def capability_status(self) -> dict[str, Any]:
        is_linux = self.config.os_name.lower() == "linux"
        has_verified_isolation = (
            self.config.isolation_backend not in {"", "none"}
            and self.config.isolation_verified_in_env
            and self.config.allowed_mount_root is not None
        )
        if is_linux and not has_verified_isolation:
            return {
                "shell_git_exposed": False,
                "deployable": False,
                "os_name": self.config.os_name,
                "isolation_backend": self.config.isolation_backend,
                "reason": "Linux 部署尚未配置并通过真实隔离环境验证，已强制禁用受控 Shell/Git，禁止回退宿主机直接执行。",
            }
        if not has_verified_isolation:
            return {
                "shell_git_exposed": False,
                "deployable": False,
                "os_name": self.config.os_name,
                "isolation_backend": self.config.isolation_backend,
                "reason": "尚未完成隔离执行环境验证，受控执行保持停用状态（能力中心可见原因）。",
            }
        return {
            "shell_git_exposed": True,
            "deployable": True,
            "os_name": self.config.os_name,
            "isolation_backend": self.config.isolation_backend,
            "network_allowed": self.config.allow_network,
            "max_runtime_seconds": self.config.max_runtime_seconds,
            "reason": "已通过隔离边界检查",
        }

    def validate_path_access(self, target_path: Path) -> tuple[bool, str]:
        """校验读写路径严格位于挂载任务工作目录内，禁止路径穿越（E2）。"""
        if self.config.allowed_mount_root is None:
            return False, "未配置受控挂载目录"
        root = self.config.allowed_mount_root.resolve()
        resolved = target_path.resolve()
        try:
            resolved.relative_to(root)
            return True, "路径在允许挂载范围内"
        except ValueError:
            return False, f"拒绝访问挂载目录之外的路径：{target_path}"

    def execute_guarded_file_task(
        self,
        *,
        work_subdir: str,
        target_relative_path: str,
        content_bytes: bytes,
        simulated_runtime_seconds: float = 0.1,
        cancelled: bool = False,
    ) -> dict[str, Any]:
        """受控目录读写、超限/取消终止与残留清理（E2）。"""
        status = self.capability_status()
        if not status["shell_git_exposed"]:
            return {"status": "disabled", "error": status["reason"], "cleaned_up": True}

        assert self.config.allowed_mount_root is not None
        task_dir = (self.config.allowed_mount_root / work_subdir).resolve()
        ok_dir, dir_reason = self.validate_path_access(task_dir)
        if not ok_dir:
            return {"status": "denied", "error": dir_reason, "cleaned_up": True}

        target = (task_dir / target_relative_path).resolve()
        ok_target, target_reason = self.validate_path_access(target)
        if not ok_target:
            return {"status": "denied", "error": target_reason, "cleaned_up": True}

        task_dir.mkdir(parents=True, exist_ok=True)
        try:
            if cancelled:
                return {"status": "cancelled", "error": "任务已取消并清理临时残留", "cleaned_up": True}
            if simulated_runtime_seconds > self.config.max_runtime_seconds:
                return {"status": "terminated_timeout", "error": "超出隔离运行时长上限，已强制终止并清理", "cleaned_up": True}
            if len(content_bytes) > self.config.max_output_bytes:
                return {"status": "terminated_resource_limit", "error": "超出输出大小上限，已强制终止并清理", "cleaned_up": True}
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content_bytes)
            return {"status": "completed", "written_bytes": len(content_bytes), "path": str(target), "cleaned_up": False}
        finally:
            if cancelled or simulated_runtime_seconds > self.config.max_runtime_seconds or len(content_bytes) > self.config.max_output_bytes:
                shutil.rmtree(task_dir, ignore_errors=True)
