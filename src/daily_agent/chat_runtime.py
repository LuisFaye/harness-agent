"""HTTP 对话的请求级运行配置。授权和工具列表不跨请求共享。"""
from __future__ import annotations

from typing import Any
import math

from daily_agent.attachment_service import IMAGE_SUFFIXES
from daily_agent.config import load_config_file, load_settings
from daily_agent.deep_file_reader import DeepFileReader
from daily_agent.errors import MissingConfigError
from daily_agent.model_provider import model_supports_vision
from daily_agent.model_router import ModelPoolEntry, ModelPoolRouter
from daily_agent.s4_tool_retrieval import DynamicToolSelector, ToolCatalogEntry
from daily_agent.tool_governance import ToolGovernanceManager
from daily_agent.tool_registry import ToolRegistry
from daily_agent.agent_catalog import build_definitions


def model_pool(settings, config):
    # 备用模型只继承当前连接，不能指定新的服务地址或密钥。
    others = config.get("fallback_models", [])
    names = [settings.model_id]
    if isinstance(others, list):
        names.extend(x.strip() for x in others if isinstance(x, str) and x.strip())
    return ModelPoolRouter([
        ModelPoolEntry(name, settings.model_provider, supports_vision=model_supports_vision(name),
                       is_default=i == 0, priority=i)
        for i, name in enumerate(dict.fromkeys(names))
    ])


def attachment_tools(service, user_id, session_id, ids, evidence_catalog=None):
    if not ids:
        return []
    allowed = frozenset(ids)
    reader = DeepFileReader(attachment_service=service)
    catalog = evidence_catalog if isinstance(evidence_catalog, dict) else {}

    def check(file_id):
        if file_id not in allowed:
            raise PermissionError("附件不属于本轮输入")
        service.get(file_id, user_id=user_id, session_id=session_id)

    def mint(record, result, *, locator: str, snippet: str, source_tool: str) -> dict:
        ev_id = f"ev-{len(catalog) + 1:02d}"
        payload = dict(result)
        payload["evidence_id"] = ev_id
        payload["locator"] = locator
        catalog[ev_id] = {
            "evidence_id": ev_id,
            "file_id": record.id,
            "file_version": str(payload.get("file_version") or ""),
            "filename": record.filename,
            "locator": locator,
            "snippet": str(snippet or "")[:400],
            "source_tool": source_tool,
            "record_kind": "source_excerpt",
            "provenance_verified": True,
            "invalidated": False,
        }
        return payload

    def attachment_outline(file_id: str) -> dict:
        """获取当前附件目录：PDF 页数、Excel 工作表、文本行数或图片尺寸。图片无需按页深读。"""
        check(file_id)
        return reader.inspect_outline(file_id, user_id=user_id)

    def attachment_read(file_id: str, file_version: str, start: int, end: int, sheet: str = "") -> dict:
        """按范围补读 PDF 页或 Excel 工作表行。从 1 开始，读表时必须给出 sheet 名称。图片直接返回尺寸信息。"""
        check(file_id)
        record = service.get(file_id, user_id=user_id, session_id=session_id)
        if record.suffix.lower() in IMAGE_SUFFIXES:
            outline = reader.inspect_outline(file_id, user_id=user_id)
            if file_version and outline.get("file_version") != file_version:
                raise ValueError(
                    f"文件版本已变更（请求={file_version}，当前={outline.get('file_version')}），请重新获取目录。"
                )
            return mint(
                record,
                outline,
                locator="图片",
                snippet=str(outline.get("coverage") or "图片内容由视觉输入提供"),
                source_tool="attachment_read",
            )
        if start < 1 or end < start or end - start >= (500 if sheet else 20):
            raise ValueError("每次最多读取 500 行或 20 页。")
        if sheet:
            result = reader.read_excel_range(file_id, user_id=user_id, file_version=file_version,
                                             sheet_name=sheet, start_row=start, end_row=end)
            rows_preview = [", ".join(str(c) for c in r if c is not None) for r in (result.get("rows") or [])[:8]]
            return mint(
                record,
                result,
                locator=f"工作表 {sheet} 第 {start}-{end} 行",
                snippet=" ; ".join(rows_preview) or "（空范围）",
                source_tool="attachment_read",
            )
        result = reader.read_pdf_pages(file_id, user_id=user_id, file_version=file_version,
                                       start_page=start, end_page=end)
        snippet_parts = [f"P{p['page']}: {p['text']}" for p in result.get("pages", []) if p.get("text")]
        locator = f"第 {start} 页" if start == end else f"第 {start}-{end} 页"
        return mint(
            record,
            result,
            locator=locator,
            snippet=" | ".join(snippet_parts) or "（所选页面无可读文本）",
            source_tool="attachment_read",
        )

    def attachment_aggregate(file_id: str, file_version: str, column: str) -> dict:
        """对 Excel 全部工作表逐行汇总指定金额列并复核合计。"""
        check(file_id)
        record = service.get(file_id, user_id=user_id, session_id=session_id)
        result = reader.aggregate_excel_full(file_id, user_id=user_id, file_version=file_version,
                                            value_column_name=column)
        return mint(
            record,
            result,
            locator=f"全表汇总列：{column}",
            snippet=f"rows={result.get('rows_counted')}, total={result.get('total_sum')}",
            source_tool="attachment_aggregate",
        )

    return [attachment_outline, attachment_read, attachment_aggregate]


class TurnGovernance(ToolGovernanceManager):
    def __init__(self, shared, projects, user_id, project_id):
        super().__init__()
        self.shared = shared
        self.projects = projects
        self.user_id = user_id
        self.project_id = project_id
        self.names = set()

    def _record_audit(self, **kwargs):
        self.shared._record_audit(**kwargs)

    def effective_allowed_tools(self, *, user_id, project_id, task_id):
        if (user_id, project_id) != (self.user_id, self.project_id):
            return set()
        allowed = self.shared.restrict_registered(self.names, user_id, project_id, task_id)
        try:
            definitions = build_definitions()
            if definitions is None:
                # 真正调用工具时已经离开构建阶段，实时检查禁用和撤权。
                definitions = ToolRegistry().list_tools()
            permitted = None
            if project_id:
                project = self.projects.get_project(project_id, user_id=user_id)
                if project.allowed_tools:
                    permitted = set(project.allowed_tools)
            aliases = {}
            for entry in definitions:
                aliases.setdefault(entry.name, set()).add(entry.tool_id)
                if not entry.enabled:
                    allowed.discard(entry.name)
            if permitted is not None:
                allowed = {name for name in allowed if name in permitted or
                           (aliases.get(name) and aliases[name] <= permitted)}
            return allowed
        except Exception:
            return set()

    def bind(self, tools, selector, permissions):
        self.names = set(tools)
        permissions.clear()
        permissions.update(self.effective_allowed_tools(user_id=self.user_id, project_id=self.project_id, task_id=None))
        for name, tool in tools.items():
            if name in permissions:
                desc = getattr(tool, "description", "") or getattr(tool, "__doc__", "") or name
                selector.register(ToolCatalogEntry(name, name, desc, required_permissions=(name,)))


class ChatTurn:
    def __init__(self, runtime, user_id, session_id, project_id, attachment_ids):
        projects, attachments, manager, _startup_settings = runtime
        self.project_store = projects
        self.project_id = project_id
        self.governance = TurnGovernance(manager, projects, user_id, project_id)
        self.config = load_config_file().get("model", {})
        # 设置页保存后立即生效：模型池按当前配置构建，不沿用进程启动时的缓存。
        self.router = model_pool(load_settings(), self.config)
        self.evidence_catalog: dict[str, Any] = {}
        self.tools = attachment_tools(
            attachments, user_id, session_id, attachment_ids, evidence_catalog=self.evidence_catalog
        )
        self.audit: dict[str, Any] = {}

    def options(self, *, images=False, pending=False, fast=False):
        if self.project_id:
            self.project_store.get_project(self.project_id, user_id=self.governance.user_id)
        limit = self.config.get("budget_limit_usd")
        spent = self.config.get("budget_spent_usd")
        if any(type(x) not in (int, float) or not math.isfinite(x) or x < 0
               for x in (spent, limit) if x is not None):
            raise MissingConfigError("服务端费用配置无效。")
        if limit is not None and spent is None:
            raise MissingConfigError("已配置费用限制，但缺少服务端用量记录。")
        opts = dict(project_store=self.project_store, project_id=self.project_id,
                    model_router=self.router, budget_limit_usd=limit, budget_spent_usd=spent or 0)
        if not fast:
            opts.update(governance_manager=self.governance, tool_selector=DynamicToolSelector(),
                        user_permissions=set(), has_image=images, has_pending_confirmation=pending,
                        extra_tools=self.tools)
        return opts

    def fallback(self, images):
        failed = self.audit.get("selected_model_id") or self.router.default_model().model_id
        choice = self.router.select_fallback_on_timeout(failed_model_id=failed, has_image=images)
        if not choice.selected_model_id or choice.selected_model_id == failed:
            return False
        self.router = ModelPoolRouter([m for m in self.router.models if m.model_id == choice.selected_model_id])
        self.audit["switched_from"] = failed
        return True

