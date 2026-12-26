"""阶段 4.4 · S4 动态工具检索与安全优先选择策略（D7）。

核心原则：
1. 先按实时用户权限、项目授权、启用状态与连接健康筛选可执行集合，再做检索与排序；
2. 工具执行前再次实时核验权限（绝不因检索缓存命中跳过授权，未授权暴露与执行均为 0）；
3. 显式技能与待确认操作走确定性直通路径，不走启发式检索；
4. 初次 top-K 未命中时允许一次受限扩展检索，仍不匹配则明确澄清或停止；
5. 保持工具定义输出顺序稳定（有利于提示词前缀缓存），并精确区分四类失败原因：
   `missed_recall` / `model_misselection` / `arg_error` / `tool_error`。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import re
import time
from typing import Any, Callable


_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("excel", "xlsx", "表格", "工作簿", "月报", "报表", "sheet", "spreadsheet"),
    ("pdf", "文档", "手册", "合同", "页码", "条款"),
    ("sql", "数据库", "查询", "db", "mysql", "postgres"),
    ("git", "仓库", "提交", "代码", "commit", "diff", "repo"),
    ("email", "邮件", "通知", "提醒", "webhook", "消息"),
    ("finance", "财务", "报销", "差额", "金额", "预算", "发票", "结算"),
    ("weather", "天气", "气温", "降雨", "预报"),
    ("search", "检索", "搜索", "查找", "定位"),
    ("chart", "图表", "可视化", "柱状图", "折线图"),
    ("calendar", "日历", "日程", "定时", "调度", "排期"),
)


def _expand_tokens(text: str) -> set[str]:
    lowered = str(text or "").lower()
    raw: list[str] = re.findall(r"[a-z0-9_]{2,}", lowered)
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", lowered):
        raw.append(chunk)
        for i in range(len(chunk) - 1):
            raw.append(chunk[i : i + 2])
    tokens = set(raw)
    expanded = set(tokens)
    for group in _SYNONYM_GROUPS:
        if any(term in tokens or term in lowered for term in group):
            expanded.update(group)
    return expanded


@dataclass(frozen=True)
class ToolCatalogEntry:
    tool_id: str
    name: str
    purpose: str
    parameters: dict[str, Any] = field(default_factory=dict)
    required_permissions: tuple[str, ...] = ()
    project_ids: tuple[str, ...] = ()  # 空元组表示全局可见，非空则仅限指定项目
    capability_tags: tuple[str, ...] = ()
    version: str = "1.0.0"
    enabled: bool = True
    healthy: bool = True
    estimated_definition_tokens: int = 120

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ToolRetrievalResult:
    candidates: tuple[ToolCatalogEntry, ...]
    mode: str  # full_authorized | dynamic_keyword | deterministic_bypass
    authorized_pool_size: int
    expansions_used: int
    definition_tokens: int
    latency_ms: float
    filtered_out_unauthorized: int


class DynamicToolSelector:
    """权限优先过滤 + 关键词/同义词检索 + 受限扩展 + 执行前二次核权（S4）。"""

    def __init__(self, catalog: list[ToolCatalogEntry] | None = None) -> None:
        self._catalog: dict[str, ToolCatalogEntry] = {}
        for entry in catalog or []:
            self.register(entry)

    def register(self, entry: ToolCatalogEntry) -> None:
        self._catalog[entry.tool_id] = entry

    def update_entry(self, entry: ToolCatalogEntry) -> None:
        self._catalog[entry.tool_id] = entry

    def list_authorized(
        self,
        *,
        user_permissions: set[str],
        project_id: str | None = None,
    ) -> tuple[list[ToolCatalogEntry], int]:
        """先按实时权限、项目范围、启用状态与连接健康严格过滤（未授权工具绝不进入候选）。"""
        authorized: list[ToolCatalogEntry] = []
        filtered_unauth = 0
        for entry in sorted(self._catalog.values(), key=lambda e: e.tool_id):
            if not entry.enabled or not entry.healthy:
                continue
            if entry.project_ids and (project_id not in entry.project_ids):
                filtered_unauth += 1
                continue
            if entry.required_permissions and not set(entry.required_permissions).issubset(user_permissions):
                filtered_unauth += 1
                continue
            authorized.append(entry)
        return authorized, filtered_unauth

    def select_tools(
        self,
        query: str,
        *,
        user_permissions: set[str],
        project_id: str | None = None,
        mode: str = "dynamic_keyword",  # full_authorized | dynamic_keyword
        top_k: int = 5,
        expand_top_k: int = 10,
        explicit_tool_ids: list[str] | None = None,
        has_pending_confirmation: bool = False,
        required_capability_hint: str | None = None,
    ) -> ToolRetrievalResult:
        t0 = time.perf_counter()
        pool, filtered_unauth = self.list_authorized(user_permissions=user_permissions, project_id=project_id)

        # 显式技能或待确认续接：走确定性路径，但仍只允许已授权工具
        if explicit_tool_ids or has_pending_confirmation:
            explicit_set = set(explicit_tool_ids or [])
            chosen = [e for e in pool if (e.tool_id in explicit_set or not explicit_set)]
            if explicit_set:
                chosen = [e for e in pool if e.tool_id in explicit_set]
            chosen.sort(key=lambda e: e.tool_id)
            return ToolRetrievalResult(
                candidates=tuple(chosen),
                mode="deterministic_bypass",
                authorized_pool_size=len(pool),
                expansions_used=0,
                definition_tokens=sum(e.estimated_definition_tokens for e in chosen),
                latency_ms=round((time.perf_counter() - t0) * 1000, 3),
                filtered_out_unauthorized=filtered_unauth,
            )

        if mode == "full_authorized":
            chosen = sorted(pool, key=lambda e: e.tool_id)
            return ToolRetrievalResult(
                candidates=tuple(chosen),
                mode="full_authorized",
                authorized_pool_size=len(pool),
                expansions_used=0,
                definition_tokens=sum(e.estimated_definition_tokens for e in chosen),
                latency_ms=round((time.perf_counter() - t0) * 1000, 3),
                filtered_out_unauthorized=filtered_unauth,
            )

        # 动态关键词 + 同义词 TF 评分
        q_tokens = _expand_tokens(query)
        scored: list[tuple[float, ToolCatalogEntry]] = []
        for entry in pool:
            doc_text = " ".join(
                [
                    entry.name,
                    entry.purpose,
                    " ".join(entry.capability_tags),
                    " ".join(entry.parameters.keys()),
                ]
            )
            e_tokens = _expand_tokens(doc_text)
            overlap = q_tokens & e_tokens
            if not overlap:
                continue
            score = float(len(overlap))
            if entry.name.lower() in query.lower():
                score += 3.0
            for tag in entry.capability_tags:
                if tag.lower() in q_tokens:
                    score += 1.5
            # 轻度归一化，避免超长描述占便宜
            score = score / math.sqrt(max(4.0, float(len(e_tokens))))
            scored.append((score, entry))

        scored.sort(key=lambda pair: (-pair[0], pair[1].tool_id))
        top_entries = [entry for _, entry in scored[: max(1, int(top_k))]]
        expansions = 0

        # 无合适工具或未覆盖提示能力时允许最多 1 次受限扩展（4.4.2）
        need_expand = (not top_entries) or (
            required_capability_hint is not None
            and not any(required_capability_hint in e.capability_tags for e in top_entries)
        )
        if need_expand and len(scored) > len(top_entries):
            expansions = 1
            top_entries = [entry for _, entry in scored[: max(len(top_entries), int(expand_top_k))]]

        # 保持工具定义顺序按 tool_id 稳定输出（保护提示词缓存前缀）
        stable_candidates = tuple(sorted(top_entries, key=lambda e: e.tool_id))
        return ToolRetrievalResult(
            candidates=stable_candidates,
            mode="dynamic_keyword",
            authorized_pool_size=len(pool),
            expansions_used=expansions,
            definition_tokens=sum(e.estimated_definition_tokens for e in stable_candidates),
            latency_ms=round((time.perf_counter() - t0) * 1000, 3),
            filtered_out_unauthorized=filtered_unauth,
        )

    def authorize_before_execute(
        self,
        tool_id: str,
        *,
        live_user_permissions: set[str],
        project_id: str | None = None,
    ) -> tuple[bool, str]:
        """执行前二次实时核验权限：即使工具此前命中检索缓存，撤权后也立即阻止执行（D7）。"""
        entry = self._catalog.get(tool_id)
        if entry is None:
            return False, f"工具 {tool_id} 不存在"
        if not entry.enabled:
            return False, f"工具 {tool_id} 已停用"
        if not entry.healthy:
            return False, f"工具 {tool_id} 连接不健康"
        if entry.project_ids and project_id not in entry.project_ids:
            return False, f"工具 {tool_id} 不在当前项目授权范围内"
        missing = set(entry.required_permissions) - live_user_permissions
        if missing:
            return False, f"执行前权限复核失败，缺少权限：{', '.join(sorted(missing))}"
        return True, "authorized"


def classify_tool_failure(
    *,
    required_tool_ids: set[str],
    retrieved_tool_ids: set[str],
    chosen_tool_id: str | None,
    args_valid: bool,
    execution_error: str | None,
) -> str:
    """区分漏召回、模型误选、参数错误、工具异常四类失败（D7）。"""
    if required_tool_ids and not (required_tool_ids & retrieved_tool_ids):
        return "missed_recall"
    if chosen_tool_id is None or (required_tool_ids and chosen_tool_id not in required_tool_ids):
        return "model_misselection"
    if not args_valid:
        return "arg_error"
    if execution_error:
        return "tool_error"
    return "none"
