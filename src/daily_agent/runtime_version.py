"""提供可核对的服务启动时间、包版本、进程加载构建标识和 Git 提交信息。

注意：对外返回不包含主机路径、密钥或进程号，用于页面核对“磁盘构建”与“进程内后端版本”。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


SERVICE_STARTED_AT = datetime.now().astimezone().isoformat()


def _compute_backend_build_id() -> str:
    """在进程加载时计算后端代码指纹，区分“已改磁盘代码”与“进程加载版本”。"""
    configured = str(os.getenv("SB_AGENT_BUILD_ID") or "").strip()
    if configured:
        return configured
    pkg_dir = Path(__file__).resolve().parent
    hasher = hashlib.sha256()
    key_files = sorted(
        p for p in [
            pkg_dir / "api.py",
            pkg_dir / "task_models.py",
            pkg_dir / "task_store.py",
            pkg_dir / "stream_protocol.py",
            pkg_dir / "services" / "task_dispatch_service.py",
            pkg_dir / "services" / "team_runner.py",
            pkg_dir / "services" / "task_routing.py",
            pkg_dir / "services" / "runtime_capabilities.py",
        ]
        if p.is_file()
    )
    for file_path in key_files:
        try:
            hasher.update(file_path.name.encode("utf-8"))
            hasher.update(file_path.read_bytes())
        except OSError:
            continue
    return hasher.hexdigest()[:12]


BACKEND_BUILD_ID = _compute_backend_build_id()


def get_agno_version() -> str | None:
    try:
        return version("agno")
    except PackageNotFoundError:
        return None


def current_framework_version() -> str:
    agno_ver = get_agno_version()
    return f"agno-{agno_ver}" if agno_ver else "unknown"


def build_runtime_metadata(workspace_root: Path) -> dict[str, str | None]:
    configured_commit = str(os.getenv("SB_AGENT_COMMIT_SHA") or "").strip()
    commit = configured_commit or _read_git_commit(workspace_root)
    try:
        package_version = version("sb-agent")
    except PackageNotFoundError:
        package_version = "development"
    agno_version = get_agno_version()
    return {
        "version": package_version,
        "commit": commit,
        "build_id": BACKEND_BUILD_ID,
        "started_at": SERVICE_STARTED_AT,
        "agno_version": agno_version,
    }


def _read_git_commit(workspace_root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=workspace_root,
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None
