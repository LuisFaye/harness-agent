"""Phase B/C/D · 原生 Agno Team 多智能体协作执行器。

核心职责：
1. 按任务场景与 AgentProfile 配置构建隔离的原生 Agno `Team`（`coordinate` / `tasks`）与 `Agent` 成员；
2. 强制隔离每个成员的授权资料、工具定义（S2/S4）与共享预算（S1），所有读工具由服务端签发可复查的证据编号；
3. 使用异步安全的 `tool_hooks`（正确 await 协程并原样返回异步生成器，规避 2.2 节反例），
   在派发前校验依赖无环、并发上限（<=2）、权限、计划版本与取消标记；
4. 消费 `Team.arun(stream=True, stream_events=True, yield_run_output=True)`，经由 `TeamEventDispatcher`
   单序映射为 NDJSON 2.0 `trace_updated` / `status_updated` 并持久化至 `TaskMemberRepository`；
5. 运行后由 S6 独立校验实际工具命中、来源覆盖、证据真伪与内容非空，支持单只读分支有限自动重试（<=1）
   及断点/修订后保留已验收分支的增量续跑。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
import uuid

from agno.agent import Agent
from agno.team import Team, TeamMode

from daily_agent.attachment_service import AttachmentRecord, AttachmentService
from daily_agent.config import Settings, load_settings
from daily_agent.deep_file_reader import DeepFileAccessError, DeepFileReader
from daily_agent.model_provider import build_model
from daily_agent.services.agent_profiles import (
    AgentProfile,
    AgentProfileStore,
    resolve_effective_member_tools,
)
from daily_agent.services.evidence_verifier import (
    RECORD_KIND_ANALYSIS_OPINION,
    RECORD_KIND_COMPUTABLE_RESULT,
    RECORD_KIND_REVIEW_VERDICT,
    RECORD_KIND_SOURCE_EXCERPT,
    detect_external_source_impersonation,
    validate_review_references,
    verify_grounded_claims,
)
from daily_agent.services.runtime_capabilities import CollaborationFeatureFlags
from daily_agent.services.task_actions import TaskMemberRepository
from daily_agent.services.team_events import TeamEventDispatcher
from daily_agent.services.usage_ledger import UsageLedger, instrument_model_for_ledger
from daily_agent.task_models import (
    STEP_STATUS_COMPLETED,
    STEP_STATUS_FAILED,
    STEP_STATUS_INVALIDATED,
    STEP_STATUS_PENDING,
    STEP_STATUS_RUNNING,
    TASK_STATUS_CANCELLED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_PAUSED,
    TaskAttempt,
    TaskMemberAttempt,
    TaskRecord,
    TaskStep,
    utc_now_iso,
)
from daily_agent.task_store import StaleWorkerError, TaskStore
from daily_agent.tool_governance import ToolGovernanceManager

logger = logging.getLogger(__name__)

_EVIDENCE_ID_RE = re.compile(r"\bev-\d{2,4}\b")
_MAX_DYNAMIC_STEPS = 6


@dataclass(frozen=True)
class MemberSpec:
    """单个协作子智能体的隔离运行规格。"""

    member_instance_id: str  # 仅小写字母/数字/连字符，确保 Agno 2.7.3 delegate_task_to_member 精确命中
    display_name: str
    step_id: str
    role: str
    profile_id: str
    profile_revision: int
    scope_summary: str
    bound_file_ids: tuple[str, ...] = ()
    bound_filenames: tuple[str, ...] = ()
    bound_code_dir: Path | None = None
    allowed_tools: tuple[str, ...] = ()
    dispatch_allowed_tools: tuple[str, ...] = ()
    model_ref: str = "default"
    output_contract: str = "member_findings_v1"


@dataclass
class S6VerificationResult:
    passed: bool
    summary: str
    defects: list[str] = field(default_factory=list)
    failed_member_ids: list[str] = field(default_factory=list)
    failed_claim_details: list[dict[str, Any]] = field(default_factory=list)
    verified_evidence_ids: list[str] = field(default_factory=list)
    member_tool_hits: dict[str, int] = field(default_factory=dict)
    source_evidence_count: int = 0
    opinion_count: int = 0
    review_verdict_count: int = 0
    real_search_count: int = 0
    not_provided_items: list[str] = field(default_factory=list)
    temporarily_unverifiable_items: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "summary": self.summary,
            "defects": list(self.defects),
            "failed_member_ids": list(self.failed_member_ids),
            "failed_claim_details": [dict(d) for d in self.failed_claim_details],
            "verified_evidence_ids": list(self.verified_evidence_ids),
            "member_tool_hits": dict(self.member_tool_hits),
            "source_evidence_count": self.source_evidence_count,
            "opinion_count": self.opinion_count,
            "review_verdict_count": self.review_verdict_count,
            "real_search_count": self.real_search_count,
            "not_provided_items": list(self.not_provided_items),
            "temporarily_unverifiable_items": list(self.temporarily_unverifiable_items),
        }


@dataclass
class TeamExecutionResult:
    status: str  # success | error | cancelled | needs_input | needs_verification | paused
    response_text: str
    task: TaskRecord | None = None
    framework_run_id: str | None = None
    team_mode: str = "coordinate"
    member_runs: list[dict[str, Any]] = field(default_factory=list)
    evidence_catalog: dict[str, dict[str, Any]] = field(default_factory=dict)
    s6_report: dict[str, Any] | None = None
    usage_summary: dict[str, Any] | None = None
    concurrency_telemetry: dict[str, Any] | None = None
    stop_reason: str = ""
    missing_info: list[str] = field(default_factory=list)
    deduped: bool = False


ModelFactory = Callable[[str, str], Any]
# (role_or_instance_id, model_ref) -> Agno Model


def _default_model_factory(settings: Settings | None = None) -> ModelFactory:
    resolved = settings or load_settings()

    def _factory(role_or_instance_id: str, model_ref: str) -> Any:
        del role_or_instance_id
        if model_ref and model_ref != "default":
            from dataclasses import replace

            return build_model(replace(resolved, model_id=model_ref))
        return build_model(resolved)

    return _factory


def _file_sha256_prefix(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _classify_member_display_and_id(
    index: int,
    filename: str,
    scenario: str,
) -> tuple[str, str]:
    lower = filename.lower()
    if scenario == "doc_compare":
        if "合同" in filename or "contract" in lower:
            return "contract-reader", "合同核对员"
        if "纪要" in filename or "验收" in filename or "minutes" in lower:
            return "minutes-reader", "纪要核对员"
        return f"doc-reader-{index + 1}", f"资料核对员 {index + 1}"
    if scenario == "multi_doc_contradiction":
        if "公告" in filename or "更正" in filename or "notice" in lower:
            return f"notice-reader-{index + 1}", "公告核对员"
        return f"doc-reader-{index + 1}", f"材料核对员 {index + 1}"
    if scenario == "data_anomaly":
        if "订单" in filename or "order" in lower:
            return "orders-analyst", "订单分析员"
        if "退款" in filename or "refund" in lower:
            return "refunds-analyst", "退款分析员"
        return f"data-analyst-{index + 1}", f"数据分析员 {index + 1}"
    if scenario == "code_review":
        return f"code-reviewer-{index + 1}", f"代码审阅员 {index + 1}"
    return f"member-reader-{index + 1}", f"资料核对员 {index + 1}"


def build_collaboration_plan(
    *,
    scenario: str,
    attachments: list[AttachmentRecord],
    profile_store: AgentProfileStore,
    profile_override_id: str | None = None,
    code_directory: Path | None = None,
    governance_manager: ToolGovernanceManager | None = None,
    user_id: str | None = None,
    project_id: str | None = None,
    task_id: str | None = None,
    permission_mode: str = "ask",
) -> tuple[list[MemberSpec], list[TaskStep], dict[str, int]]:
    """根据场景、授权附件与当前启用的 AgentProfile 生成成员规格与初始步骤清单。"""
    coordinator = profile_store.get_profile("coordinator")
    if not coordinator.enabled:
        raise PermissionError("主智能体角色配置已停用，无法启动协作任务。")

    # 无附件或单附件的多视角调研 / 方案评审场景：资料检索员 + 独立审查员分工
    if scenario == "general_research_review":
        research_prof = profile_store.get_profile(profile_override_id or "research")
        review_prof = profile_store.get_profile("review")
        if not research_prof.enabled:
            raise PermissionError(f"智能体角色 {research_prof.name} 已停用，无法派发新任务。")
        if not review_prof.enabled:
            raise PermissionError(f"智能体角色 {review_prof.name} 已停用，无法派发新任务。")
        bound_ids = tuple(att.id for att in attachments)
        bound_names = tuple(att.filename for att in attachments)
        research_res = resolve_effective_member_tools(
            profile=research_prof,
            has_bound_attachments=bool(bound_ids),
            has_bound_code_dir=False,
            governance_manager=governance_manager,
            user_id=user_id,
            project_id=project_id,
            task_id=task_id,
            permission_mode=permission_mode,
        )
        review_res = resolve_effective_member_tools(
            profile=review_prof,
            has_bound_attachments=False,
            has_bound_code_dir=False,
            governance_manager=governance_manager,
            user_id=user_id,
            project_id=project_id,
            task_id=task_id,
            permission_mode=permission_mode,
        )
        specs = [
            MemberSpec(
                member_instance_id="research-analyst",
                display_name=research_prof.name,
                step_id="s1",
                role=research_prof.role,
                profile_id=research_prof.profile_id,
                profile_revision=research_prof.revision,
                scope_summary="多维度方案调研与结构化论据整理" + (f"（参考 {', '.join(bound_names)}）" if bound_names else ""),
                bound_file_ids=bound_ids,
                bound_filenames=bound_names,
                allowed_tools=research_res.effective_tools,
                dispatch_allowed_tools=research_res.effective_tools,
                model_ref=research_prof.model_ref,
                output_contract=research_prof.output_contract,
            ),
            MemberSpec(
                member_instance_id="review-specialist",
                display_name=review_prof.name,
                step_id="s2",
                role=review_prof.role,
                profile_id=review_prof.profile_id,
                profile_revision=review_prof.revision,
                scope_summary="独立审查假设前提、风险盲区与反方权衡",
                allowed_tools=review_res.effective_tools,
                dispatch_allowed_tools=review_res.effective_tools,
                model_ref=review_prof.model_ref,
                output_contract=review_prof.output_contract,
            ),
        ]
        s1_criteria = (
            ["实际调用绑定附件只读工具读取指定材料", "签发可复查原文依据编号"]
            if bound_ids
            else ["实际调用授权分析登记工具", "签发可复查分析记录编号（不冒充外部检索）"]
        )
        steps = [
            TaskStep(
                step_id="s1",
                title=f"{research_prof.name}梳理核心维度与论据",
                depends_on=[],
                acceptance_criteria=s1_criteria,
                assigned_member=research_prof.name,
                deliverable="结构化维度调研与论据清单",
            ),
            TaskStep(
                step_id="s2",
                title=f"{review_prof.name}核查风险与反方盲区",
                depends_on=["s1"],
                acceptance_criteria=["调取前序依据并独立审查", "明确列出风险、边界条件与不确定项"],
                assigned_member=review_prof.name,
                deliverable="独立风险审查与反方权衡意见",
            ),
            TaskStep(
                step_id="synthesize",
                title="主智能体综合论据与审查结论",
                depends_on=["s1", "s2"],
                acceptance_criteria=["综合正反两方依据，区分原文与分析意见，不编造外部来源"],
                assigned_member=coordinator.name,
                deliverable="带依据编号的综合决策答复",
            ),
        ]
        revs = {
            coordinator.profile_id: coordinator.revision,
            research_prof.profile_id: research_prof.revision,
            review_prof.profile_id: review_prof.revision,
        }
        return specs, steps, revs

    role_for_scenario = {
        "doc_compare": "document",
        "multi_doc_contradiction": "document",
        "data_anomaly": "data",
        "code_review": "code",
    }.get(scenario, "document")

    target_profile_id = profile_override_id or role_for_scenario
    profile = profile_store.get_profile(target_profile_id)
    if not profile.enabled:
        raise PermissionError(f"智能体角色 {profile.name}（{profile.profile_id}）已停用，无法派发新任务。")

    profile_revisions: dict[str, int] = {
        coordinator.profile_id: coordinator.revision,
        profile.profile_id: profile.revision,
    }

    specs: list[MemberSpec] = []
    steps: list[TaskStep] = []
    used_ids: set[str] = set()

    if scenario == "code_review" and code_directory is not None and not attachments:
        # 授权代码目录按文件拆分为最多 2 个审阅分支（定义/配置 vs 调用端）
        source_files = sorted(
            p for p in code_directory.rglob("*")
            if p.is_file() and p.suffix.lower() in {".py", ".ts", ".tsx", ".js", ".json", ".yaml", ".yml", ".toml", ".md"}
        )
        mid = max(1, (len(source_files) + 1) // 2)
        groups = [source_files[:mid], source_files[mid:]] if len(source_files) > 1 else [source_files]
        for idx, group in enumerate(groups):
            if not group:
                continue
            mid_id = f"code-reviewer-{idx + 1}"
            dname = "定义与配置审阅员" if idx == 0 else "调用端审阅员"
            step_id = f"s{idx + 1}"
            rel_names = tuple(str(p.relative_to(code_directory)) for p in group)
            code_res = resolve_effective_member_tools(
                profile=profile,
                has_bound_attachments=False,
                has_bound_code_dir=True,
                governance_manager=governance_manager,
                user_id=user_id,
                project_id=project_id,
                task_id=task_id,
                permission_mode=permission_mode,
            )
            specs.append(
                MemberSpec(
                    member_instance_id=mid_id,
                    display_name=dname,
                    step_id=step_id,
                    role=profile.role,
                    profile_id=profile.profile_id,
                    profile_revision=profile.revision,
                    scope_summary=f"代码目录：{', '.join(rel_names[:3])}" + ("…" if len(rel_names) > 3 else ""),
                    bound_filenames=rel_names,
                    bound_code_dir=code_directory,
                    allowed_tools=code_res.effective_tools,
                    dispatch_allowed_tools=code_res.effective_tools,
                    model_ref=profile.model_ref,
                    output_contract=profile.output_contract,
                )
            )
            steps.append(
                TaskStep(
                    step_id=step_id,
                    title=f"{dname}审阅授权源码",
                    depends_on=[],
                    acceptance_criteria=["实际调用只读代码工具", "提供文件路径与行号依据"],
                    assigned_member=dname,
                    deliverable="带行号的源码核对发现",
                )
            )
    else:
        for idx, att in enumerate(attachments[: _MAX_DYNAMIC_STEPS - 1]):
            base_id, base_name = _classify_member_display_and_id(idx, att.filename, scenario)
            member_id = base_id
            suffix = 2
            while member_id in used_ids:
                member_id = f"{base_id}-{suffix}"
                suffix += 1
            used_ids.add(member_id)
            step_id = f"s{idx + 1}"
            file_ver = _file_sha256_prefix(Path(att.storage_path)) if Path(att.storage_path).is_file() else "unknown"
            att_res = resolve_effective_member_tools(
                profile=profile,
                has_bound_attachments=True,
                has_bound_code_dir=False,
                governance_manager=governance_manager,
                user_id=user_id,
                project_id=project_id,
                task_id=task_id,
                permission_mode=permission_mode,
            )
            specs.append(
                MemberSpec(
                    member_instance_id=member_id,
                    display_name=base_name,
                    step_id=step_id,
                    role=profile.role,
                    profile_id=profile.profile_id,
                    profile_revision=profile.revision,
                    scope_summary=f"{att.filename}（版本 {file_ver[:8]}）",
                    bound_file_ids=(att.id,),
                    bound_filenames=(att.filename,),
                    allowed_tools=att_res.effective_tools,
                    dispatch_allowed_tools=att_res.effective_tools,
                    model_ref=profile.model_ref,
                    output_contract=profile.output_contract,
                )
            )
            steps.append(
                TaskStep(
                    step_id=step_id,
                    title=f"{base_name}读取 {att.filename}",
                    depends_on=[],
                    acceptance_criteria=["实际调用受控只读工具", "签发可回读原文依据编号"],
                    input_versions={att.id: file_ver},
                    assigned_member=base_name,
                    deliverable=f"{att.filename} 结构化发现与依据",
                )
            )

    synth_deps = [s.step_id for s in steps]
    steps.append(
        TaskStep(
            step_id="synthesize",
            title="主智能体对照证据并汇总",
            depends_on=synth_deps,
            acceptance_criteria=["所有必做成员均有真实工具依据", "冲突并列呈现，不编造缺失项"],
            assigned_member=coordinator.name,
            deliverable="带原文依据编号的最终答复",
        )
    )
    return specs, steps, profile_revisions


def _parse_member_output(raw_text: str) -> tuple[list[dict[str, Any]], list[str], list[str], str]:
    """解析成员输出中的 findings / evidence_refs / missing / status（容忍纯文本或 JSON 块）。"""
    text = str(raw_text or "").strip()
    if not text:
        return [], [], [], "empty"
    # 尝试提取 JSON 对象
    candidate = text
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        candidate = fence.group(1)
    elif "{" in text and "}" in text:
        start = text.find("{")
        end = text.rfind("}")
        if end > start:
            candidate = text[start : end + 1]
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            raw_findings = parsed.get("findings")
            findings: list[dict[str, Any]] = []
            if isinstance(raw_findings, list):
                for item in raw_findings:
                    if isinstance(item, dict):
                        findings.append(item)
                    else:
                        findings.append({"summary": str(item)})
            ev_refs = [str(x) for x in (parsed.get("evidence_refs") or []) if str(x).strip()]
            # 也提取 findings 内部的 evidence_ref
            for f in findings:
                if f.get("evidence_ref"):
                    ev_refs.append(str(f["evidence_ref"]))
                for er in f.get("evidence_refs") or []:
                    ev_refs.append(str(er))
            missing = [str(x) for x in (parsed.get("missing") or []) if str(x).strip()]
            status = str(parsed.get("status") or "ok").strip()
            return findings, list(dict.fromkeys(ev_refs)), missing, status
    except (ValueError, TypeError):
        pass

    # 回退纯文本提取
    ev_refs = list(dict.fromkeys(_EVIDENCE_ID_RE.findall(text)))
    missing: list[str] = []
    if re.search(r"未提供|缺失|未找到|无.*金额|未提及", text):
        missing.append("成员报告部分目标字段在原文中未提供")
    return [{"summary": text[:500]}], ev_refs, missing, "ok"


class _SharedRunState:
    """父任务与所有子成员共享的线程安全运行状态（预算、证据库、并发计数与时间戳）。"""

    def __init__(
        self,
        *,
        task_id: str,
        user_id: str,
        plan_version: int,
        lease_token: int,
        max_tool_calls: int,
        max_parallel: int,
        allow_parallel: bool,
        task_store: TaskStore,
        member_repo: TaskMemberRepository,
        profile_store: AgentProfileStore,
        dispatcher: TeamEventDispatcher,
        governance_manager: ToolGovernanceManager | None = None,
        cancellation_check: Callable[[], bool] | None = None,
        valid_member_ids: set[str] | None = None,
        existing_evidence_catalog: dict[str, dict[str, Any]] | None = None,
        existing_used_calls: int = 0,
        project_id: str | None = None,
        permission_mode: str = "ask",
        input_bindings: dict[str, Any] | None = None,
    ) -> None:
        self.task_id = task_id
        self.user_id = user_id
        self.project_id = project_id
        self.permission_mode = permission_mode
        self.input_bindings: dict[str, Any] = dict(input_bindings or {})
        self.plan_version = plan_version
        self.lease_token = lease_token
        self.max_tool_calls = max(1, int(max_tool_calls))
        self.max_parallel = max(1, min(2, int(max_parallel)))
        self.allow_parallel = allow_parallel
        self.task_store = task_store
        self.member_repo = member_repo
        self.profile_store = profile_store
        self.dispatcher = dispatcher
        self.governance_manager = governance_manager
        self.cancellation_check = cancellation_check
        self.valid_member_ids = set(valid_member_ids or set())

        self._lock = threading.RLock()
        self.used_tool_calls = int(existing_used_calls)
        self.delegation_calls = 0
        self.evidence_catalog: dict[str, dict[str, Any]] = dict(existing_evidence_catalog or {})
        self._ev_counter = len(self.evidence_catalog)
        self.member_attempts: dict[str, TaskMemberAttempt] = {}  # member_instance_id -> latest attempt
        self.member_tool_hits: dict[str, int] = {}
        self.tool_timings: list[dict[str, Any]] = []
        self.in_flight = 0
        self.peak_in_flight = 0
        self.dynamic_tasks: dict[str, dict[str, Any]] = {}  # framework_task_id -> meta
        self.framework_run_id: str | None = None
        self.cancelled_member_ids: set[str] = set()
        self.security_rejections: list[dict[str, Any]] = []
        self.denied_attempts: list[dict[str, Any]] = []
        self.member_looked_up_evidences: dict[str, set[str]] = {}
        self.member_lookup_called: set[str] = set()
        self.real_search_count: int = 0

    def is_cancelled(self) -> bool:
        if self.cancellation_check and self.cancellation_check():
            return True
        if not self.task_store.verify_active_lease(self.task_id, user_id=self.user_id, lease_token=self.lease_token):
            return True
        return False

    def is_member_cancelled(self, member_instance_id: str) -> bool:
        with self._lock:
            if member_instance_id in self.cancelled_member_ids:
                return True
            att = self.member_attempts.get(member_instance_id)
            if att and (att.cancel_requested or att.state == "cancelled"):
                return True
        try:
            rec = self.task_store.get_task(self.task_id, user_id=self.user_id)
            if rec.cancel_requested or rec.status == TASK_STATUS_CANCELLED:
                return True
            if rec.plan_version != self.plan_version:
                return True
            for m in rec.member_runs:
                if m.member_instance_id == member_instance_id and (m.cancel_requested or m.state == "cancelled"):
                    with self._lock:
                        self.cancelled_member_ids.add(member_instance_id)
                    return True
        except Exception:
            pass
        return False

    def check_profile_enabled(
        self,
        profile_id: str,
        *,
        member_id: str | None = None,
        step_id: str | None = None,
        tool_name: str | None = None,
    ) -> AgentProfile:
        prof = self.profile_store.get_profile(profile_id)
        if not prof.enabled:
            self.record_rejection(
                "profile_disabled",
                f"角色 {profile_id} 已停用",
                member_id=member_id,
                tool_name=tool_name,
                step_id=step_id,
                profile_revision=prof.revision,
            )
            raise PermissionError(f"角色配置 {profile_id} 已被停用，禁止继续调用工具。")
        return prof

    def authorize_member_tool(self, spec: MemberSpec, tool_name: str) -> AgentProfile:
        """钩子与工具入口共用的执行前实时授权复核（不扣预算、不记录被拒原文）。"""
        if self.is_cancelled():
            self.record_rejection(
                "task_cancelled_or_stale_lease",
                "任务已取消或执行权已失效，停止工具调用",
                member_id=spec.member_instance_id,
                tool_name=tool_name,
                step_id=spec.step_id,
                profile_revision=spec.profile_revision,
            )
            raise RuntimeError("任务已取消或执行权已失效，停止工具调用。")
        if self.is_member_cancelled(spec.member_instance_id):
            self.record_rejection(
                "member_cancelled",
                f"成员 {spec.member_instance_id} 已被取消，停止工具调用",
                member_id=spec.member_instance_id,
                tool_name=tool_name,
                step_id=spec.step_id,
                profile_revision=spec.profile_revision,
            )
            raise StaleWorkerError(f"成员 {spec.member_instance_id} 已被取消，停止工具调用。")
        prof = self.check_profile_enabled(
            spec.profile_id,
            member_id=spec.member_instance_id,
            step_id=spec.step_id,
            tool_name=tool_name,
        )
        dispatch_cap = spec.dispatch_allowed_tools if spec.dispatch_allowed_tools is not None else spec.allowed_tools
        resolution = resolve_effective_member_tools(
            profile=prof,
            dispatch_allowed_tools=dispatch_cap,
            requested_tools=[tool_name],
            has_bound_attachments=bool(spec.bound_file_ids),
            has_bound_code_dir=spec.bound_code_dir is not None,
            governance_manager=self.governance_manager,
            user_id=self.user_id,
            project_id=self.project_id,
            task_id=self.task_id,
            permission_mode=self.permission_mode,
        )
        if tool_name not in resolution.effective_tools:
            reason_code = resolution.denial_reasons.get(tool_name, "tool_not_authorized")
            self.record_rejection(
                reason_code,
                f"角色 {spec.profile_id}@v{prof.revision} 无权在步骤 {spec.step_id} 执行工具 {tool_name}（{reason_code}）",
                member_id=spec.member_instance_id,
                tool_name=tool_name,
                step_id=spec.step_id,
                profile_revision=prof.revision,
            )
            raise PermissionError(f"工具 {tool_name} 未获授权执行（原因：{reason_code}）。")
        return prof

    def record_rejection(
        self,
        code: str,
        message: str,
        *,
        member_id: str | None = None,
        tool_name: str | None = None,
        step_id: str | None = None,
        profile_revision: int | None = None,
    ) -> None:
        entry = {
            "code": code,
            "message": message,
            "member_id": member_id,
            "step_id": step_id,
            "tool_name": tool_name,
            "profile_revision": profile_revision,
            "timestamp": utc_now_iso(),
        }
        with self._lock:
            self.security_rejections.append(entry)
            self.denied_attempts.append(entry)
        if self.governance_manager is not None:
            try:
                self.governance_manager._record_audit(
                    user_id=self.user_id,
                    project_id=self.project_id,
                    task_id=self.task_id,
                    action="team_tool_denied",
                    tool_id=tool_name or "team_guard",
                    decision="denied",
                    reason=f"{code} (step={step_id or '-'}, rev={profile_revision or '-'}): {message}",
                )
            except Exception:
                pass

    def reserve_tool_call(self, member_instance_id: str, tool_name: str) -> None:
        if self.is_cancelled():
            raise RuntimeError("任务已取消或执行权已失效，停止工具调用。")
        if self.is_member_cancelled(member_instance_id):
            raise StaleWorkerError(f"成员 {member_instance_id} 已被取消，停止工具调用。")
        with self._lock:
            if self.used_tool_calls >= self.max_tool_calls:
                self.record_rejection("budget_exceeded", f"共享工具预算已达上限 {self.max_tool_calls}", member_id=member_instance_id, tool_name=tool_name)
                raise RuntimeError(f"已达到共享工具调用预算上限（{self.max_tool_calls} 次）。")
            self.used_tool_calls += 1

    def enter_inflight(self) -> int:
        with self._lock:
            self.in_flight += 1
            if self.in_flight > self.peak_in_flight:
                self.peak_in_flight = self.in_flight
            return self.in_flight

    def leave_inflight(self) -> None:
        with self._lock:
            self.in_flight = max(0, self.in_flight - 1)

    def mint_evidence(
        self,
        *,
        file_id: str,
        file_version: str,
        filename: str,
        locator: str,
        snippet: str,
        member_run_id: str,
        step_id: str,
        tool_call_id: str | None = None,
        source_tool: str = "",
        record_kind: str = RECORD_KIND_SOURCE_EXCERPT,
        source_origin: str = "attachment",
        member_instance_id: str | None = None,
        attempt_no: int = 1,
        referenced_evidence_ids: list[str] | None = None,
        verified_lookup_scope: list[str] | None = None,
        reused_from: dict[str, Any] | None = None,
    ) -> str:
        with self._lock:
            self._ev_counter += 1
            ev_id = f"ev-{self._ev_counter:02d}"
            entry: dict[str, Any] = {
                "evidence_id": ev_id,
                "task_id": self.task_id,
                "plan_version": self.plan_version,
                "file_id": file_id,
                "file_version": file_version,
                "filename": filename,
                "locator": locator,
                "snippet": snippet[:400],
                "member_run_id": member_run_id,
                "member_instance_id": member_instance_id,
                "attempt_no": attempt_no,
                "step_id": step_id,
                "tool_call_id": tool_call_id,
                "source_tool": source_tool,
                "record_kind": record_kind,
                "source_origin": source_origin,
                "provenance_verified": bool(tool_call_id),
                "invalidated": False,
                "issued_at": utc_now_iso(),
            }
            if referenced_evidence_ids is not None:
                entry["referenced_evidence_ids"] = list(referenced_evidence_ids)
            if verified_lookup_scope is not None:
                entry["verified_lookup_scope"] = list(verified_lookup_scope)
            if reused_from is not None:
                entry["reused_from"] = dict(reused_from)
            self.evidence_catalog[ev_id] = entry
            return ev_id

    def record_member_tool_call(
        self,
        *,
        spec: MemberSpec,
        tool_name: str,
        summary: str,
        status: str,
        started_mono: float,
        finished_mono: float,
        started_iso: str,
        finished_iso: str,
        evidence_refs: list[str] | None = None,
        error_message: str | None = None,
        tool_call_id: str | None = None,
    ) -> str:
        resolved_tc_id = tool_call_id or f"tc-{uuid.uuid4().hex[:8]}"
        with self._lock:
            att = self.member_attempts.get(spec.member_instance_id)
            member_run_id = att.member_run_id if att else f"m-{spec.step_id}-{uuid.uuid4().hex[:6]}"
            attempt_no = att.attempt_no if att else 1
            if status == "completed":
                self.member_tool_hits[spec.member_instance_id] = self.member_tool_hits.get(spec.member_instance_id, 0) + 1
            timing = {
                "member_instance_id": spec.member_instance_id,
                "member_run_id": member_run_id,
                "step_id": spec.step_id,
                "tool_call_id": resolved_tc_id,
                "tool_name": tool_name,
                "status": status,
                "summary": summary,
                "started_at": started_iso,
                "finished_at": finished_iso,
                "started_mono": started_mono,
                "finished_mono": finished_mono,
                "evidence_refs": list(evidence_refs or []),
                "error_message": error_message,
            }
            self.tool_timings.append(timing)
            if att is not None:
                att.tool_calls.append(
                    {
                        "tool_call_id": resolved_tc_id,
                        "tool_name": tool_name,
                        "status": status,
                        "summary": summary,
                        "started_at": started_iso,
                        "finished_at": finished_iso,
                        "evidence_refs": list(evidence_refs or []),
                        "error_message": error_message,
                    }
                )
                for ev_id in evidence_refs or []:
                    if ev_id not in att.evidence_refs:
                        att.evidence_refs.append(ev_id)
                att.updated_at = utc_now_iso()
            total_calls = self.used_tool_calls

        self.dispatcher.emit_member_tool(
            step_id=spec.step_id,
            member_run_id=member_run_id,
            display_name=spec.display_name,
            attempt_no=attempt_no,
            tool_call_id=resolved_tc_id,
            tool_name=tool_name,
            status=status,
            summary=summary,
            evidence_refs=evidence_refs,
            total_tool_calls=total_calls,
            tool_call_limit=self.max_tool_calls,
        )
        return resolved_tc_id

    def ensure_member_attempt(
        self,
        spec: MemberSpec,
        *,
        attempt_no: int = 1,
        member_run_id: str | None = None,
        framework_task_id: str | None = None,
    ) -> TaskMemberAttempt:
        with self._lock:
            existing = self.member_attempts.get(spec.member_instance_id)
            if existing is not None and existing.attempt_no == attempt_no:
                if member_run_id and not existing.member_run_id.startswith("run-"):
                    existing.member_run_id = member_run_id
                if framework_task_id:
                    existing.framework_task_id = framework_task_id
                return existing
            m_run_id = member_run_id or f"mrun-{spec.step_id}-a{attempt_no}-{uuid.uuid4().hex[:6]}"
            att = TaskMemberAttempt(
                member_run_id=m_run_id,
                member_instance_id=spec.member_instance_id,
                step_id=spec.step_id,
                profile_id=spec.profile_id,
                profile_revision=spec.profile_revision,
                role=spec.role,
                display_name=spec.display_name,
                attempt_no=attempt_no,
                parent_framework_run_id=self.framework_run_id,
                framework_task_id=framework_task_id,
                scope_summary=spec.scope_summary,
                bound_file_ids=list(spec.bound_file_ids),
                state="assigned",
                plan_version=self.plan_version,
            )
            self.member_attempts[spec.member_instance_id] = att
            return att

    def persist_attempt(self, att: TaskMemberAttempt, new_evidences: dict[str, dict[str, Any]] | None = None) -> None:
        self.member_repo.upsert_member_attempt(
            self.task_id,
            user_id=self.user_id,
            lease_token=self.lease_token,
            attempt=att,
            new_evidences=new_evidences,
            expected_plan_version=self.plan_version,
        )


def _build_scoped_member_tools(
    *,
    spec: MemberSpec,
    state: _SharedRunState,
    attachment_service: AttachmentService,
    user_id: str,
    session_id: str,
    tool_observer: Callable[[str, str], None] | None = None,
) -> list[Any]:
    """为单个成员构建严格受控、与系统/治理/角色/派发上限/当次资源取交集的工具集合。"""
    live_profile = state.profile_store.get_profile(spec.profile_id)
    resolution = resolve_effective_member_tools(
        profile=live_profile,
        dispatch_allowed_tools=spec.dispatch_allowed_tools if spec.dispatch_allowed_tools is not None else spec.allowed_tools,
        has_bound_attachments=bool(spec.bound_file_ids),
        has_bound_code_dir=spec.bound_code_dir is not None,
        governance_manager=state.governance_manager,
        user_id=user_id,
        project_id=state.project_id,
        task_id=state.task_id,
        permission_mode=state.permission_mode,
    )
    allowed_tools = set(resolution.effective_tools)
    allowed_file_ids = frozenset(spec.bound_file_ids)
    reader = DeepFileReader(attachment_service=attachment_service)
    tools: list[Any] = []

    def _require_bound_file(file_id: str, tool_name: str) -> AttachmentRecord:
        if file_id not in allowed_file_ids:
            state.record_rejection(
                "cross_file_denied",
                f"成员 {spec.display_name} 越权请求未绑定文件 {file_id}",
                member_id=spec.member_instance_id,
                tool_name=tool_name,
                step_id=spec.step_id,
                profile_revision=spec.profile_revision,
            )
            raise PermissionError(f"无权读取文件 {file_id}：该文件不在 {spec.display_name} 的授权范围内。")
        try:
            att = attachment_service.get(file_id, user_id=user_id, session_id=session_id)
        except Exception as exc:
            state.record_rejection(
                "file_revoked_or_missing",
                f"文件 {file_id} 权限已撤销或不存在",
                member_id=spec.member_instance_id,
                tool_name=tool_name,
                step_id=spec.step_id,
                profile_revision=spec.profile_revision,
            )
            raise PermissionError(f"文件 {file_id} 无权读取或权限已撤销。") from exc
        if not Path(att.storage_path).is_file():
            state.record_rejection(
                "file_missing_on_disk",
                f"文件 {file_id} 底层存储缺失",
                member_id=spec.member_instance_id,
                tool_name=tool_name,
                step_id=spec.step_id,
                profile_revision=spec.profile_revision,
            )
            raise PermissionError(f"文件 {file_id} 不可读取。")
        return att

    if "attachment_outline" in allowed_tools and allowed_file_ids:

        async def attachment_outline(file_id: str) -> str:
            """获取授权文件的目录、页数或工作表清单与最新 file_version，读取正文前必须先调用。"""
            def _sync() -> str:
                state.authorize_member_tool(spec, "attachment_outline")
                state.reserve_tool_call(spec.member_instance_id, "attachment_outline")
                t0_mono, t0_iso = time.monotonic(), utc_now_iso()
                state.enter_inflight()
                try:
                    if tool_observer is not None:
                        tool_observer(spec.member_instance_id, "attachment_outline")
                    att = _require_bound_file(file_id, "attachment_outline")
                    result = reader.inspect_outline(file_id, user_id=user_id)
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="attachment_outline",
                        summary=f"获取目录：{att.filename}（{result.get('coverage', '')}）",
                        status="completed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                    )
                    return json.dumps(result, ensure_ascii=False)
                except Exception as exc:
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="attachment_outline",
                        summary=f"获取目录失败：{file_id}",
                        status="failed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                        error_message=str(exc),
                    )
                    raise
                finally:
                    state.leave_inflight()

            return await asyncio.to_thread(_sync)

        tools.append(attachment_outline)

    if "attachment_read" in allowed_tools and allowed_file_ids:

        async def attachment_read(
            file_id: str,
            file_version: str,
            start: int = 1,
            end: int = 10,
            sheet: str = "",
        ) -> str:
            """按文件版本与页码/工作表行/文本行范围读取授权文件，并由服务端签发可复查的证据编号 evidence_id。"""
            def _sync() -> str:
                state.authorize_member_tool(spec, "attachment_read")
                state.reserve_tool_call(spec.member_instance_id, "attachment_read")
                t0_mono, t0_iso = time.monotonic(), utc_now_iso()
                state.enter_inflight()
                try:
                    if tool_observer is not None:
                        tool_observer(spec.member_instance_id, "attachment_read")
                    att = _require_bound_file(file_id, "attachment_read")
                    suffix = Path(att.storage_path).suffix.lower()
                    image_suffixes = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
                    if suffix not in image_suffixes and (start < 1 or end < start):
                        raise ValueError("读取范围参数非法（start >= 1 且 end >= start）。")
                    if suffix == ".pdf":
                        if end - start >= 20:
                            raise ValueError("单次最多读取 20 页 PDF。")
                        result = reader.read_pdf_pages(
                            file_id,
                            user_id=user_id,
                            file_version=file_version,
                            start_page=start,
                            end_page=end,
                        )
                        locator = f"第 {start} 页" if start == end else f"第 {start}-{end} 页"
                        snippet_parts = [
                            f"P{p['page']}: {p['text']}" for p in result.get("pages", []) if p.get("text")
                        ]
                        snippet = " | ".join(snippet_parts) or "（所选页面无可读文本）"
                    elif suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                        result = reader.inspect_outline(file_id, user_id=user_id)
                        if file_version and result.get("file_version") != file_version:
                            raise ValueError(
                                f"文件版本已变更（请求={file_version}，当前={result.get('file_version')}），请重新获取目录。"
                            )
                        locator = "图片"
                        snippet = str(result.get("coverage") or "图片内容由视觉输入提供")
                    elif suffix in {".xlsx", ".xlsm", ".csv"}:
                        if end - start >= 500:
                            raise ValueError("单次最多读取 500 行表格。")
                        resolved_sheet = sheet
                        if not resolved_sheet:
                            outline = reader.inspect_outline(file_id, user_id=user_id)
                            sheets = outline.get("sheets") or []
                            resolved_sheet = str(sheets[0]["name"]) if sheets else "csv"
                        result = reader.read_excel_range(
                            file_id,
                            user_id=user_id,
                            file_version=file_version,
                            sheet_name=resolved_sheet,
                            start_row=start,
                            end_row=end,
                        )
                        locator = f"工作表 {resolved_sheet} 第 {start}-{end} 行"
                        rows_preview = [", ".join(str(c) for c in r if c is not None) for r in (result.get("rows") or [])[:8]]
                        snippet = " ; ".join(rows_preview) or "（空范围）"
                    else:
                        if end - start >= 300:
                            raise ValueError("单次最多读取 300 行文本。")
                        result = reader.read_text_lines(
                            file_id,
                            user_id=user_id,
                            file_version=file_version,
                            start_line=start,
                            end_line=end,
                        )
                        locator = f"L{start}-L{end}"
                        snippet = " | ".join(
                            f"L{ln['line']}: {ln['text']}" for ln in (result.get("lines") or [])[:8]
                        )

                    attempt = state.ensure_member_attempt(spec)
                    tc_id = f"tc-{uuid.uuid4().hex[:8]}"
                    ev_id = state.mint_evidence(
                        file_id=file_id,
                        file_version=str(result.get("file_version") or file_version),
                        filename=att.filename,
                        locator=locator,
                        snippet=snippet,
                        member_run_id=attempt.member_run_id,
                        member_instance_id=spec.member_instance_id,
                        attempt_no=attempt.attempt_no,
                        step_id=spec.step_id,
                        tool_call_id=tc_id,
                        source_tool="attachment_read",
                        record_kind=RECORD_KIND_SOURCE_EXCERPT,
                        source_origin="attachment",
                    )
                    result["evidence_id"] = ev_id
                    result["locator"] = locator
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="attachment_read",
                        summary=f"{att.filename} {locator}（{ev_id}）",
                        status="completed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                        evidence_refs=[ev_id],
                        tool_call_id=tc_id,
                    )
                    return json.dumps(result, ensure_ascii=False)
                except (DeepFileAccessError, PermissionError) as exc:
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_rejection("attachment_read_denied", str(exc), member_id=spec.member_instance_id, tool_name="attachment_read")
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="attachment_read",
                        summary=f"读取被拒绝：{file_id}",
                        status="failed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                        error_message=str(exc),
                    )
                    raise
                except Exception as exc:
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="attachment_read",
                        summary=f"读取失败：{file_id}",
                        status="failed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                        error_message=str(exc),
                    )
                    raise
                finally:
                    state.leave_inflight()

            return await asyncio.to_thread(_sync)

        tools.append(attachment_read)

    if "attachment_aggregate" in allowed_tools and allowed_file_ids:

        async def attachment_aggregate(file_id: str, file_version: str, column: str) -> str:
            """对授权 Excel 表格逐行汇总指定数值列并签发证据编号。"""
            def _sync() -> str:
                state.authorize_member_tool(spec, "attachment_aggregate")
                state.reserve_tool_call(spec.member_instance_id, "attachment_aggregate")
                t0_mono, t0_iso = time.monotonic(), utc_now_iso()
                state.enter_inflight()
                try:
                    if tool_observer is not None:
                        tool_observer(spec.member_instance_id, "attachment_aggregate")
                    att = _require_bound_file(file_id, "attachment_aggregate")
                    result = reader.aggregate_excel_full(
                        file_id,
                        user_id=user_id,
                        file_version=file_version,
                        value_column_name=column,
                    )
                    attempt = state.ensure_member_attempt(spec)
                    tc_id = f"tc-{uuid.uuid4().hex[:8]}"
                    ev_id = state.mint_evidence(
                        file_id=file_id,
                        file_version=str(result.get("file_version") or file_version),
                        filename=att.filename,
                        locator=f"全表汇总列：{column}",
                        snippet=f"rows={result.get('rows_counted')}, total={result.get('total_sum')}",
                        member_run_id=attempt.member_run_id,
                        member_instance_id=spec.member_instance_id,
                        attempt_no=attempt.attempt_no,
                        step_id=spec.step_id,
                        tool_call_id=tc_id,
                        source_tool="attachment_aggregate",
                        record_kind=RECORD_KIND_COMPUTABLE_RESULT,
                        source_origin="attachment",
                    )
                    result["evidence_id"] = ev_id
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="attachment_aggregate",
                        summary=f"{att.filename} 汇总列 {column} = {result.get('total_sum')}（{ev_id}）",
                        status="completed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                        evidence_refs=[ev_id],
                        tool_call_id=tc_id,
                    )
                    return json.dumps(result, ensure_ascii=False)
                except Exception as exc:
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="attachment_aggregate",
                        summary=f"汇总失败：{file_id}",
                        status="failed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                        error_message=str(exc),
                    )
                    raise
                finally:
                    state.leave_inflight()

            return await asyncio.to_thread(_sync)

        tools.append(attachment_aggregate)

    if spec.bound_code_dir is not None:
        base_dir = spec.bound_code_dir.resolve()
        allowed_rel = set(spec.bound_filenames)

        if "code_list" in allowed_tools:

            async def code_list() -> str:
                """列出当前成员获授权审阅的源码文件清单（只读）。"""
                def _sync() -> str:
                    state.authorize_member_tool(spec, "code_list")
                    state.reserve_tool_call(spec.member_instance_id, "code_list")
                    t0_mono, t0_iso = time.monotonic(), utc_now_iso()
                    state.enter_inflight()
                    try:
                        if tool_observer is not None:
                            tool_observer(spec.member_instance_id, "code_list")
                        files = sorted(allowed_rel)
                        t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                        state.record_member_tool_call(
                            spec=spec,
                            tool_name="code_list",
                            summary=f"列出 {len(files)} 个授权源文件",
                            status="completed",
                            started_mono=t0_mono,
                            finished_mono=t1_mono,
                            started_iso=t0_iso,
                            finished_iso=t1_iso,
                        )
                        return json.dumps({"files": files}, ensure_ascii=False)
                    finally:
                        state.leave_inflight()

                return await asyncio.to_thread(_sync)

            tools.append(code_list)

        if "code_read" in allowed_tools:

            async def code_read(rel_path: str, start_line: int = 1, end_line: int = 120) -> str:
                """按行号范围读取授权目录内的源文件并签发带行号的证据编号。"""
                def _sync() -> str:
                    state.authorize_member_tool(spec, "code_read")
                    state.reserve_tool_call(spec.member_instance_id, "code_read")
                    t0_mono, t0_iso = time.monotonic(), utc_now_iso()
                    state.enter_inflight()
                    try:
                        if tool_observer is not None:
                            tool_observer(spec.member_instance_id, "code_read")
                        cleaned = str(rel_path or "").strip().lstrip("/")
                        if allowed_rel and cleaned not in allowed_rel:
                            state.record_rejection("code_scope_denied", f"越界读取 {cleaned}", member_id=spec.member_instance_id, tool_name="code_read")
                            raise PermissionError(f"文件 {cleaned} 不在当前审阅员授权范围内。")
                        target = (base_dir / cleaned).resolve()
                        if not str(target).startswith(str(base_dir)) or not target.is_file():
                            raise PermissionError("路径越界或源文件不存在。")
                        all_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                        s = max(1, int(start_line))
                        e = min(len(all_lines), max(s, int(end_line)))
                        numbered = [{"line": idx, "text": all_lines[idx - 1]} for idx in range(s, e + 1)]
                        ver = _file_sha256_prefix(target)
                        attempt = state.ensure_member_attempt(spec)
                        tc_id = f"tc-{uuid.uuid4().hex[:8]}"
                        ev_id = state.mint_evidence(
                            file_id=f"code:{cleaned}",
                            file_version=ver,
                            filename=cleaned,
                            locator=f"L{s}-L{e}",
                            snippet=" | ".join(f"L{x['line']}: {x['text']}" for x in numbered[:8]),
                            member_run_id=attempt.member_run_id,
                            member_instance_id=spec.member_instance_id,
                            attempt_no=attempt.attempt_no,
                            step_id=spec.step_id,
                            tool_call_id=tc_id,
                            source_tool="code_read",
                            record_kind=RECORD_KIND_SOURCE_EXCERPT,
                            source_origin="code",
                        )
                        t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                        state.record_member_tool_call(
                            spec=spec,
                            tool_name="code_read",
                            summary=f"{cleaned} L{s}-L{e}（{ev_id}）",
                            status="completed",
                            started_mono=t0_mono,
                            finished_mono=t1_mono,
                            started_iso=t0_iso,
                            finished_iso=t1_iso,
                            evidence_refs=[ev_id],
                            tool_call_id=tc_id,
                        )
                        return json.dumps(
                            {
                                "file": cleaned,
                                "file_version": ver,
                                "evidence_id": ev_id,
                                "read_range": f"L{s}-L{e}",
                                "lines": numbered,
                            },
                            ensure_ascii=False,
                        )
                    finally:
                        state.leave_inflight()

                return await asyncio.to_thread(_sync)

            tools.append(code_read)

    # 资料检索员仅在显式获授 record_research_note 且无附件时提供本任务内部调研登记工具
    if "record_research_note" in allowed_tools and not allowed_file_ids:

        async def record_research_note(
            dimension: str,
            summary: str,
            source_kind: str = "analysis",
            source_ref: str = "",
        ) -> str:
            """仅向本任务内部记录登记分析意见并签发记录编号（不得冒充外部检索或原文）。"""
            def _sync() -> str:
                state.authorize_member_tool(spec, "record_research_note")
                try:
                    state.reserve_tool_call(spec.member_instance_id, "record_research_note")
                except RuntimeError as exc:
                    if "预算上限" in str(exc):
                        return json.dumps(
                            {
                                "budget_exhausted": True,
                                "message": "已达到工具调用上限，请不要再调用工具，立即基于已签发的依据输出最终 JSON 结论。",
                            },
                            ensure_ascii=False,
                        )
                    raise
                t0_mono, t0_iso = time.monotonic(), utc_now_iso()
                state.enter_inflight()
                try:
                    if tool_observer is not None:
                        tool_observer(spec.member_instance_id, "record_research_note")
                    impersonation_err = detect_external_source_impersonation(
                        source_kind=source_kind,
                        source_ref=source_ref,
                        summary=summary,
                        real_search_count=state.real_search_count,
                    )
                    if impersonation_err:
                        state.record_rejection(
                            "external_source_impersonation_denied",
                            impersonation_err,
                            member_id=spec.member_instance_id,
                            tool_name="record_research_note",
                            step_id=spec.step_id,
                            profile_revision=spec.profile_revision,
                        )
                        t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                        state.record_member_tool_call(
                            spec=spec,
                            tool_name="record_research_note",
                            summary="拒绝将分析意见伪装为外部来源",
                            status="failed",
                            started_mono=t0_mono,
                            finished_mono=t1_mono,
                            started_iso=t0_iso,
                            finished_iso=t1_iso,
                            error_message=impersonation_err,
                        )
                        raise PermissionError(impersonation_err)

                    attempt = state.ensure_member_attempt(spec)
                    tc_id = f"tc-{uuid.uuid4().hex[:8]}"
                    ev_id = state.mint_evidence(
                        file_id=f"analysis:{dimension[:32]}",
                        file_version=f"v{state.plan_version}",
                        filename="结构化分析意见",
                        locator=f"维度：{dimension}",
                        snippet=summary,
                        member_run_id=attempt.member_run_id,
                        member_instance_id=spec.member_instance_id,
                        attempt_no=attempt.attempt_no,
                        step_id=spec.step_id,
                        tool_call_id=tc_id,
                        source_tool="record_research_note",
                        record_kind=RECORD_KIND_ANALYSIS_OPINION,
                        source_origin="internal_analysis",
                    )
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="record_research_note",
                        summary=f"登记分析意见：{dimension}（{ev_id}）",
                        status="completed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                        evidence_refs=[ev_id],
                        tool_call_id=tc_id,
                    )
                    return json.dumps(
                        {
                            "evidence_id": ev_id,
                            "dimension": dimension,
                            "record_kind": RECORD_KIND_ANALYSIS_OPINION,
                            "source_kind": "analysis",
                            "summary": summary,
                        },
                        ensure_ascii=False,
                    )
                finally:
                    state.leave_inflight()

            return await asyncio.to_thread(_sync)

        tools.append(record_research_note)

    # 独立审查员只读查阅工具：严格按有效授权交集提供，禁止按角色名放行
    if "evidence_lookup" in allowed_tools:

        async def evidence_lookup() -> str:
            """只读查询本任务前序成员已由服务端签发的全部有效证据与发现，用于独立复核与挑错。"""
            def _sync() -> str:
                state.authorize_member_tool(spec, "evidence_lookup")
                state.reserve_tool_call(spec.member_instance_id, "evidence_lookup")
                t0_mono, t0_iso = time.monotonic(), utc_now_iso()
                state.enter_inflight()
                try:
                    if tool_observer is not None:
                        tool_observer(spec.member_instance_id, "evidence_lookup")
                    items = [
                        {
                            "evidence_id": ev_id,
                            "filename": entry.get("filename"),
                            "locator": entry.get("locator"),
                            "snippet": entry.get("snippet"),
                            "record_kind": entry.get("record_kind", "source_excerpt"),
                        }
                        for ev_id, entry in state.evidence_catalog.items()
                        if entry.get("task_id", state.task_id) == state.task_id
                        and not entry.get("invalidated", False)
                        and entry.get("step_id") != spec.step_id
                    ]
                    with state._lock:
                        state.member_lookup_called.add(spec.member_instance_id)
                        state.member_looked_up_evidences.setdefault(spec.member_instance_id, set()).update(
                            item["evidence_id"] for item in items
                        )
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="evidence_lookup",
                        summary=f"核查前序已签发依据 {len(items)} 条",
                        status="completed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                    )
                    return json.dumps({"evidences": items, "total": len(items)}, ensure_ascii=False)
                finally:
                    state.leave_inflight()

            return await asyncio.to_thread(_sync)

        tools.append(evidence_lookup)

    # 独立审查员内部结论登记工具：严格按有效授权交集提供，禁止按角色名放行
    if "record_review_verdict" in allowed_tools:

        async def record_review_verdict(
            dimension: str,
            risk_or_gap: str,
            recommendation: str,
            referenced_evidence_ids: str | list[str] = "",
        ) -> str:
            """仅向本任务内部记录登记独立审查发现（须先调用 evidence_lookup 查阅有效前序依据）。"""
            def _sync() -> str:
                state.authorize_member_tool(spec, "record_review_verdict")
                try:
                    state.reserve_tool_call(spec.member_instance_id, "record_review_verdict")
                except RuntimeError as exc:
                    if "预算上限" in str(exc):
                        return json.dumps(
                            {
                                "budget_exhausted": True,
                                "message": "已达到工具调用上限，请不要再调用工具，立即基于已签发的审查依据输出最终 JSON 结论。",
                            },
                            ensure_ascii=False,
                        )
                    raise
                t0_mono, t0_iso = time.monotonic(), utc_now_iso()
                state.enter_inflight()
                try:
                    if tool_observer is not None:
                        tool_observer(spec.member_instance_id, "record_review_verdict")
                    attempt = state.ensure_member_attempt(spec)
                    with state._lock:
                        lookup_called = spec.member_instance_id in state.member_lookup_called
                        looked_up_ids = set(state.member_looked_up_evidences.get(spec.member_instance_id, set()))
                        catalog_snapshot = dict(state.evidence_catalog)
                    validation = validate_review_references(
                        referenced_evidence_ids=referenced_evidence_ids,
                        lookup_called=lookup_called,
                        looked_up_ids=looked_up_ids,
                        evidence_catalog=catalog_snapshot,
                        task_id=state.task_id,
                        reviewer_step_id=spec.step_id,
                        reviewer_member_run_id=attempt.member_run_id,
                        input_bindings=state.input_bindings,
                    )
                    if not validation.valid:
                        err_code = validation.error_code or "review_reference_invalid"
                        err_msg = validation.error_message or "独立审查引用校验未通过。"
                        state.record_rejection(
                            err_code,
                            err_msg,
                            member_id=spec.member_instance_id,
                            tool_name="record_review_verdict",
                            step_id=spec.step_id,
                            profile_revision=spec.profile_revision,
                        )
                        t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                        state.record_member_tool_call(
                            spec=spec,
                            tool_name="record_review_verdict",
                            summary=f"审查结论被拒（{err_code}）",
                            status="failed",
                            started_mono=t0_mono,
                            finished_mono=t1_mono,
                            started_iso=t0_iso,
                            finished_iso=t1_iso,
                            error_message=err_msg,
                        )
                        raise PermissionError(err_msg)

                    ref_text = ", ".join(validation.normalized_refs)
                    snippet = f"风险/盲区：{risk_or_gap}；建议：{recommendation}"
                    if ref_text:
                        snippet += f"（复核依据：{ref_text}）"
                    tc_id = f"tc-{uuid.uuid4().hex[:8]}"
                    ev_id = state.mint_evidence(
                        file_id=f"review:{dimension[:32]}",
                        file_version=f"v{state.plan_version}",
                        filename="独立审查记录",
                        locator=f"审查维度：{dimension}",
                        snippet=snippet,
                        member_run_id=attempt.member_run_id,
                        member_instance_id=spec.member_instance_id,
                        attempt_no=attempt.attempt_no,
                        step_id=spec.step_id,
                        tool_call_id=tc_id,
                        source_tool="record_review_verdict",
                        record_kind=RECORD_KIND_REVIEW_VERDICT,
                        source_origin="internal_review",
                        referenced_evidence_ids=validation.normalized_refs,
                        verified_lookup_scope=sorted(looked_up_ids),
                    )
                    t1_mono, t1_iso = time.monotonic(), utc_now_iso()
                    state.record_member_tool_call(
                        spec=spec,
                        tool_name="record_review_verdict",
                        summary=f"登记审查结论：{dimension}（{ev_id}）",
                        status="completed",
                        started_mono=t0_mono,
                        finished_mono=t1_mono,
                        started_iso=t0_iso,
                        finished_iso=t1_iso,
                        evidence_refs=[ev_id],
                        tool_call_id=tc_id,
                    )
                    return json.dumps(
                        {
                            "evidence_id": ev_id,
                            "dimension": dimension,
                            "record_kind": RECORD_KIND_REVIEW_VERDICT,
                            "referenced_evidence_ids": validation.normalized_refs,
                            "risk_or_gap": risk_or_gap,
                            "recommendation": recommendation,
                        },
                        ensure_ascii=False,
                    )
                finally:
                    state.leave_inflight()

            return await asyncio.to_thread(_sync)

        tools.append(record_review_verdict)

    return tools


def _check_dynamic_dag_no_cycle(tasks_map: dict[str, dict[str, Any]]) -> bool:
    indegree = {tid: len(meta.get("depends_on") or []) for tid, meta in tasks_map.items()}
    adj: dict[str, list[str]] = {tid: [] for tid in tasks_map}
    for tid, meta in tasks_map.items():
        for dep in meta.get("depends_on") or []:
            if dep in adj:
                adj[dep].append(tid)
    q = [tid for tid, deg in indegree.items() if deg == 0]
    seen = 0
    while q:
        cur = q.pop(0)
        seen += 1
        for nxt in adj[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                q.append(nxt)
    return seen == len(tasks_map)


def _build_async_member_hook(spec: MemberSpec, state: _SharedRunState):
    """Agno 异步安全成员工具钩子：与工具入口共用授权复核（不重复扣预算）。"""

    async def _member_hook(function_name: str, function_call: Callable[..., Any], arguments: dict[str, Any]) -> Any:
        state.authorize_member_tool(spec, function_name)
        res = function_call(**(arguments or {}))
        if inspect.isawaitable(res):
            return await res
        return res

    return _member_hook


def _build_async_team_hook(
    *,
    state: _SharedRunState,
    spec_by_id: dict[str, MemberSpec],
    parallel_semaphore: asyncio.Semaphore,
):
    """Agno 2.7.3 异步安全 Team 协调工具钩子（在委派/建任务/并行执行前实时拦截）。"""

    async def _team_hook(function_name: str, function_call: Callable[..., Any], arguments: dict[str, Any]) -> Any:
        args = dict(arguments or {})
        if state.is_cancelled():
            raise RuntimeError("任务已取消或执行权已失效，停止继续委派。")

        if function_name == "create_task":
            assignee = str(args.get("assignee") or "").strip()
            depends_on = [str(d) for d in (args.get("depends_on") or []) if str(d).strip()]
            if len(state.dynamic_tasks) >= _MAX_DYNAMIC_STEPS:
                state.record_rejection("max_steps_exceeded", f"动态步骤数超过上限 {_MAX_DYNAMIC_STEPS}", tool_name=function_name)
                return f"ERROR: 单任务动态步骤数上限为 {_MAX_DYNAMIC_STEPS}，请勿继续拆分。"
            if assignee and assignee not in state.valid_member_ids:
                state.record_rejection("unknown_assignee", f"未知成员 {assignee}", tool_name=function_name)
                return f"ERROR: 未知成员 {assignee}，仅允许委派给已授权成员：{sorted(state.valid_member_ids)}。"
            for dep in depends_on:
                if dep not in state.dynamic_tasks:
                    state.record_rejection("missing_dependency", f"依赖任务 {dep} 不存在", tool_name=function_name)
                    return f"ERROR: 依赖的任务编号 {dep} 不存在，禁止创建无效依赖。"
            # 试算是否存在循环依赖
            prospective_id = f"prospective-{len(state.dynamic_tasks) + 1}"
            prospective = {**state.dynamic_tasks, prospective_id: {"depends_on": depends_on}}
            if not _check_dynamic_dag_no_cycle(prospective):
                state.record_rejection("cyclic_dependency", "检测到循环依赖", tool_name=function_name)
                return "ERROR: 任务计划存在循环依赖，已拒绝创建。"

        elif function_name == "delegate_task_to_member":
            member_id = str(args.get("member_id") or "").strip()
            spec = spec_by_id.get(member_id)
            if spec is None:
                state.record_rejection("unknown_member", f"委派给未知成员 {member_id}", tool_name=function_name)
                return f"ERROR: 未找到授权成员 {member_id}。"
            state.check_profile_enabled(spec.profile_id)
            if state.is_member_cancelled(member_id):
                return f"ERROR: 成员 {spec.display_name} 已被取消，不再派发。"
            state.delegation_calls += 1

        elif function_name == "execute_task":
            member_id = str(args.get("member_id") or "").strip()
            task_id_arg = str(args.get("task_id") or "").strip()
            meta = state.dynamic_tasks.get(task_id_arg)
            if meta:
                for dep in meta.get("depends_on") or []:
                    dep_meta = state.dynamic_tasks.get(dep)
                    if dep_meta and dep_meta.get("status") != "completed":
                        state.record_rejection("dependency_not_met", f"依赖 {dep} 尚未完成", tool_name=function_name)
                        return f"ERROR: 前置依赖任务 {dep} 尚未完成，禁止提前执行 {task_id_arg}。"
            if member_id:
                spec = spec_by_id.get(member_id)
                if spec is None:
                    state.record_rejection("unknown_member", f"执行未知成员 {member_id}", tool_name=function_name)
                    return f"ERROR: 未找到授权成员 {member_id}。"
                state.check_profile_enabled(spec.profile_id)
                if state.is_member_cancelled(member_id):
                    return f"ERROR: 成员 {spec.display_name} 已取消。"
            state.delegation_calls += 1

        elif function_name == "execute_tasks_parallel":
            task_ids = [str(t) for t in (args.get("task_ids") or []) if str(t).strip()]
            if not state.allow_parallel:
                state.record_rejection("parallel_disabled", "当前阶段或配置禁止并行执行", tool_name=function_name)
                return "ERROR: 当前配置未开启并行派发，请使用 execute_task 按序执行。"
            if len(task_ids) > state.max_parallel:
                state.record_rejection(
                    "parallel_batch_limit",
                    f"单批并行数 {len(task_ids)} 超过上限 {state.max_parallel}",
                    tool_name=function_name,
                )
                return (
                    f"ERROR: 单批并行任务数上限为 {state.max_parallel}（本次请求 {len(task_ids)} 个）。"
                    "请拆分为每批最多 2 个任务依次派发，不得静默丢弃其余任务。"
                )
            for tid in task_ids:
                meta = state.dynamic_tasks.get(tid)
                if meta:
                    for dep in meta.get("depends_on") or []:
                        dep_meta = state.dynamic_tasks.get(dep)
                        if dep_meta and dep_meta.get("status") != "completed":
                            return f"ERROR: 任务 {tid} 的前置依赖 {dep} 尚未完成，不能并行启动。"
            state.delegation_calls += len(task_ids)
            async with parallel_semaphore:
                res = function_call(**args)
                if inspect.isawaitable(res):
                    return await res
                return res

        res = function_call(**args)
        if inspect.isawaitable(res):
            return await res
        return res

    return _team_hook


def _build_member_instructions(
    spec: MemberSpec,
    scenario: str,
    active_requirements: list[str],
    effective_tools: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    tools_set = set(effective_tools if effective_tools is not None else spec.allowed_tools)
    file_hints = [
        f"- file_id={fid} ({fname})"
        for fid, fname in zip(spec.bound_file_ids, spec.bound_filenames)
    ]
    req_text = "；".join(active_requirements) if active_requirements else ""
    lines = [
        f"你是协作子成员【{spec.display_name}】（角色：{spec.role}）。",
        "你只能使用当前获授的可见工具并读取分配给你的授权资料，严禁编造原文、日期、金额、行号、外部来源或证据编号。",
        "若目标字段在原文中确实未提供，必须在 missing 中明确说明，严禁臆测补全。",
        "最终仅输出紧凑 JSON：{\"findings\":[{\"item\":\"...\",\"value\":\"...\",\"locator\":\"...\",\"evidence_ref\":\"ev-01\"}],\"evidence_refs\":[\"ev-01\"],\"missing\":[],\"status\":\"ok\"}。",
    ]
    if not tools_set:
        lines.append(
            "【必需工具缺失】你当前没有任何可用工具。请不要调用工具，不要宣称已读取原文、已联网或已完成独立复核，请在 missing 中明确说明缺少必需工具并结束。"
        )
    else:
        lines.append(f"当前实际可用工具：{', '.join(sorted(tools_set))}。")
        if {"attachment_outline", "attachment_read", "attachment_aggregate"} & tools_set:
            if "attachment_outline" in tools_set and "attachment_read" in tools_set:
                lines.append("请先调用 attachment_outline 取得最新 file_version，再按范围调用 attachment_read 读取指定材料并记录返回的 evidence_id。")
            elif "attachment_outline" in tools_set:
                lines.append("当前仅授权 attachment_outline（缺少正文读取工具 attachment_read），请说明因工具受限无法读取正文，不要编造原文。")
            if "attachment_aggregate" in tools_set:
                lines.append("涉及表格全列数值汇总时，可调用 attachment_aggregate 获取可复算结果。")
        if {"code_list", "code_read"} & tools_set:
            lines.append("请使用授权源码工具（" + ", ".join(sorted({"code_list", "code_read"} & tools_set)) + "）读取指定文件并记录带行号的 evidence_id。")
        if "record_research_note" in tools_set:
            lines.append("请围绕核心维度提炼为 3~5 条结构化分析发现，调用 record_research_note 登记（最多 5 次；仅作分析意见，严禁冒充联网搜索或项目库原文），然后输出带 evidence_ref 的 JSON。")
        if "evidence_lookup" in tools_set and "record_review_verdict" in tools_set:
            lines.append("请先调用 evidence_lookup 查阅本任务前序已签发的有效依据，再调用 record_review_verdict 登记 2~4 条关键盲区、风险或边界条件，仅引用实际查阅到的编号。")
        elif "evidence_lookup" in tools_set:
            lines.append("当前仅授权 evidence_lookup 查阅前序依据，未授权 record_review_verdict 登记独立审查结论；请勿宣称已登记独立复核结论，在 missing 中注明缺少登记权限。")
        elif "record_review_verdict" in tools_set:
            lines.append("当前缺少 evidence_lookup 查阅工具，无法先查阅前序有效依据，严禁跳过查阅直接签发独立审查结论，请在 missing 中说明。")
    if file_hints:
        lines.append("你的专属授权资料：\n" + "\n".join(file_hints))
    if spec.bound_code_dir is not None:
        lines.append(f"你的专属授权源码文件：{', '.join(spec.bound_filenames)}")
    if req_text:
        lines.append(f"当前有效要求：{req_text}")
    if scenario == "doc_compare":
        lines.append("重点核对并提取：交付日期与含税金额（若原文无某项则写入 missing）。")
    return lines


def _build_coordinator_instructions(
    *,
    specs: list[MemberSpec],
    team_mode: str,
    scenario: str,
    reused_summaries: list[str],
    active_requirements: list[str],
) -> list[str]:
    member_lines = [
        f"- member_id=`{s.member_instance_id}` | 名称={s.display_name} | 负责范围={s.scope_summary}"
        for s in specs
    ]
    lines = [
        "你是主智能体（Coordinator）。你不直接持有原始资料读取工具，必须把读取与核对任务委派给对应的子成员。",
        "你只能引用子成员真实返回的 evidence_id（如 ev-01），严禁虚构不存在的证据编号或自行补全原文缺失字段。",
        "当两份材料的日期、金额或结论存在分歧时，必须清晰算出差异并并列双方证据，不得擅自认定哪一方生效（除非存在明确生效日期的更正公告证据）。",
        "可用子成员清单：\n" + "\n".join(member_lines),
    ]
    if team_mode == "tasks":
        lines.append("请使用任务工具先创建清晰的任务与依赖，再派发执行，待全部前置核对完成后汇总。")
    else:
        lines.append("请依次使用 delegate_task_to_member 向每位子成员下发只读核对任务，汇总后给出可复查的最终答复。")
    if reused_summaries:
        lines.append("以下分支已在前序步骤验收通过，可直接复用，无需重复派发：\n" + "\n".join(reused_summaries))
    if active_requirements:
        lines.append("当前任务生效口径：" + "；".join(active_requirements))
    if scenario == "data_anomaly":
        lines.append("注意：这是多表关联与异常定位任务，请按订单号关联计算已匹配净额，并将无法匹配的记录单列待核对，切勿简单做两期月报相减。")
    return lines


def _extract_usage_from_run_output(run_output: Any) -> dict[str, Any]:
    """从 TeamRunOutput 与 member_responses 提取去重用量；价格未知时保持 None 而非 0。"""
    metrics = getattr(run_output, "metrics", None)
    input_tokens = None
    output_tokens = None
    total_tokens = None
    if metrics is not None:
        in_tok = getattr(metrics, "input_tokens", None)
        out_tok = getattr(metrics, "output_tokens", None)
        tot_tok = getattr(metrics, "total_tokens", None)
        if isinstance(in_tok, int) and in_tok > 0:
            input_tokens = in_tok
        if isinstance(out_tok, int) and out_tok > 0:
            output_tokens = out_tok
        if isinstance(tot_tok, int) and tot_tok > 0:
            total_tokens = tot_tok
        elif input_tokens is not None or output_tokens is not None:
            total_tokens = int(input_tokens or 0) + int(output_tokens or 0)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cost_usd": None,  # 定价未配置时不按 0 虚报
        "pricing_status": "unknown",
    }


def verify_team_execution_s6(
    *,
    required_specs: list[MemberSpec],
    reused_member_ids: set[str],
    state: _SharedRunState,
    final_response_text: str,
    scenario: str,
) -> S6VerificationResult:
    """S6 独立验收：以服务端真实工具记录与证据目录为准，不轻信 TeamRunCompleted 或模型自述。"""
    defects: list[str] = []
    failed_members: list[str] = []
    verified_ev: list[str] = []
    hits_snapshot = dict(state.member_tool_hits)

    # 1. 检查主回答非空
    if not str(final_response_text or "").strip():
        defects.append("主智能体未生成有效的最终汇总回答（空输出）。")

    # 2. 检查主回答中引用的所有 ev-XX 均由服务端真实签发（防止伪造引用）
    cited_in_final = set(_EVIDENCE_ID_RE.findall(str(final_response_text or "")))
    fabricated_final = sorted(ev for ev in cited_in_final if ev not in state.evidence_catalog)
    if fabricated_final:
        defects.append(f"最终回答引用了未经服务端签发的伪造证据编号：{', '.join(fabricated_final)}。")

    # 3. 逐个核对必需成员的实际执行与证据
    for spec in required_specs:
        if spec.member_instance_id in reused_member_ids:
            continue
        att = state.member_attempts.get(spec.member_instance_id)
        tool_hits = int(hits_snapshot.get(spec.member_instance_id, 0))
        if att is None:
            defects.append(f"必需成员 {spec.display_name}（{spec.member_instance_id}）未被实际委派执行。")
            failed_members.append(spec.member_instance_id)
            continue
        if att.state in {"failed", "cancelled"}:
            defects.append(f"成员 {spec.display_name} 执行失败或已取消：{att.error_message or att.state}。")
            failed_members.append(spec.member_instance_id)
            continue
        if tool_hits <= 0:
            defects.append(f"成员 {spec.display_name} 实际只读工具命中次数为 0（疑似仅由模型自述完成）。")
            failed_members.append(spec.member_instance_id)
            continue
        # 检查成员引用的证据是否均为服务端签发且属于其步骤
        member_fabricated = [ev for ev in att.evidence_refs if ev not in state.evidence_catalog]
        if member_fabricated:
            defects.append(f"成员 {spec.display_name} 提交了未签发证据编号：{', '.join(member_fabricated)}。")
            failed_members.append(spec.member_instance_id)
            continue
        if not att.evidence_refs and not att.missing:
            defects.append(f"成员 {spec.display_name} 既未提交有效原文依据也未说明缺失项。")
            failed_members.append(spec.member_instance_id)
            continue
        if not att.findings and not att.missing:
            defects.append(f"成员 {spec.display_name} 输出为空，缺少结构化发现或缺失说明。")
            failed_members.append(spec.member_instance_id)
            continue
        verified_ev.extend(att.evidence_refs)

    # 4. 校验安全拒绝拦截（必需步骤遭拒后禁止仅靠模型自述通过验收）
    blocking_rejection_codes = {
        "cross_file_denied",
        "file_revoked_or_missing",
        "profile_disabled",
        "not_in_profile_allowed_tools",
        "not_in_dispatch_scope",
        "revoked_or_denied_by_governance",
        "tool_not_authorized",
        "role_not_permitted",
        "external_source_impersonation_denied",
        "review_before_lookup",
        "review_missing_references",
        "review_unknown_evidence",
        "review_cross_task_evidence",
        "review_invalidated_evidence",
        "review_self_reference",
        "review_uninspected_evidence",
        "review_stale_version",
    }
    for rej in state.security_rejections:
        if rej["code"] in blocking_rejection_codes:
            if not any(rej["message"] in d for d in defects):
                defects.append(f"授权/来源校验拦截：{rej['message']}。")
            if rej.get("member_id") and rej["member_id"] not in failed_members:
                failed_members.append(str(rej["member_id"]))

    # 5. 字段复算、来源归属、版本一致性与更正公告范围核验（P0-1B）
    grounded_report = verify_grounded_claims(
        task_id=state.task_id,
        evidence_catalog=state.evidence_catalog,
        member_attempts=state.member_attempts,
        input_bindings=state.input_bindings,
        final_response_text=final_response_text,
        real_search_count=state.real_search_count,
        required_specs=required_specs,
    )
    for d in grounded_report.defects:
        if d not in defects:
            defects.append(d)
    for fm in grounded_report.failed_member_ids:
        if fm not in failed_members:
            failed_members.append(fm)

    verified_unique = list(dict.fromkeys(verified_ev))
    if not verified_unique and not defects and required_specs:
        defects.append("本任务未产生任何经服务端验证的原文依据。")

    passed = len(defects) == 0
    summary = (
        f"S6 验收通过：核验 {len(required_specs)} 个成员分支，"
        f"原文依据 {grounded_report.source_evidence_count} 条、"
        f"分析意见 {grounded_report.opinion_count} 条、"
        f"独立审查 {grounded_report.review_verdict_count} 条。"
        if passed
        else f"S6 验收未通过（{len(defects)} 项缺陷）：{defects[0]}"
    )
    return S6VerificationResult(
        passed=passed,
        summary=summary,
        defects=defects,
        failed_member_ids=list(dict.fromkeys(failed_members)),
        failed_claim_details=list(grounded_report.failed_claim_details),
        verified_evidence_ids=verified_unique,
        member_tool_hits=hits_snapshot,
        source_evidence_count=grounded_report.source_evidence_count,
        opinion_count=grounded_report.opinion_count,
        review_verdict_count=grounded_report.review_verdict_count,
        real_search_count=grounded_report.real_search_count,
        not_provided_items=grounded_report.not_provided_items,
        temporarily_unverifiable_items=grounded_report.temporarily_unverifiable_items,
    )


class TeamCollaborationRunner:
    """原生 Agno Team 协作运行器，统一支撑 /ask、/ask/stream 与 /tasks/{id}/execute 恢复。"""

    def __init__(
        self,
        *,
        task_store: TaskStore,
        attachment_service: AttachmentService,
        profile_store: AgentProfileStore | None = None,
        governance_manager: ToolGovernanceManager | None = None,
        flags: CollaborationFeatureFlags | None = None,
        model_factory: ModelFactory | None = None,
        settings: Settings | None = None,
        tool_observer: Callable[[str, str], None] | None = None,
    ) -> None:
        self.task_store = task_store
        self.member_repo = TaskMemberRepository(task_store)
        self.attachment_service = attachment_service
        self.profile_store = profile_store or AgentProfileStore()
        self.governance_manager = governance_manager
        self.flags = flags
        self.settings = settings
        self.model_factory = model_factory
        self.tool_observer = tool_observer

    def _resolved_flags(self) -> CollaborationFeatureFlags:
        return self.flags or CollaborationFeatureFlags.from_runtime_config()

    def _resolved_model_factory(self) -> ModelFactory:
        if self.model_factory is not None:
            return self.model_factory
        # 协作成员同样按当前配置选模型，避免设置页保存后仍打到启动时的旧模型。
        return _default_model_factory()

    def run_task(
        self,
        *,
        task: TaskRecord,
        user_id: str,
        session_id: str,
        run_id: str,
        attachments: list[AttachmentRecord],
        team_mode: str = "coordinate",
        scenario: str = "doc_compare",
        route_reason: str = "",
        use_parallel: bool = False,
        profile_override_id: str | None = None,
        code_directory: Path | None = None,
        permission_mode: str = "ask",
        emit_trace: Callable[[dict[str, Any]], None] | None = None,
        emit_status: Callable[[dict[str, Any]], None] | None = None,
        emit_delta: Callable[[str], None] | None = None,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> TeamExecutionResult:
        """同步桥接执行原生 Agno Team.arun，保证单父运行单事件序列。"""
        return asyncio.run(
            self.arun_task(
                task=task,
                user_id=user_id,
                session_id=session_id,
                run_id=run_id,
                attachments=attachments,
                team_mode=team_mode,
                scenario=scenario,
                route_reason=route_reason,
                use_parallel=use_parallel,
                profile_override_id=profile_override_id,
                code_directory=code_directory,
                permission_mode=permission_mode,
                emit_trace=emit_trace,
                emit_status=emit_status,
                emit_delta=emit_delta,
                cancellation_check=cancellation_check,
            )
        )

    async def arun_task(
        self,
        *,
        task: TaskRecord,
        user_id: str,
        session_id: str,
        run_id: str,
        attachments: list[AttachmentRecord],
        team_mode: str = "coordinate",
        scenario: str = "doc_compare",
        route_reason: str = "",
        use_parallel: bool = False,
        profile_override_id: str | None = None,
        code_directory: Path | None = None,
        permission_mode: str = "ask",
        emit_trace: Callable[[dict[str, Any]], None] | None = None,
        emit_status: Callable[[dict[str, Any]], None] | None = None,
        emit_delta: Callable[[str], None] | None = None,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> TeamExecutionResult:
        flags = self._resolved_flags()
        effective_mode = "tasks" if team_mode == "tasks" and flags.task_planning else "coordinate"
        effective_parallel = bool(use_parallel and effective_mode == "tasks" and flags.parallel_readonly)

        # 1. 构建成员与步骤规格（固定派发时的角色版本和最大权限交集）
        specs, built_steps, profile_revisions = build_collaboration_plan(
            scenario=scenario,
            attachments=attachments,
            profile_store=self.profile_store,
            profile_override_id=profile_override_id,
            code_directory=code_directory,
            governance_manager=self.governance_manager,
            user_id=user_id,
            project_id=task.project_id,
            task_id=task.task_id,
            permission_mode=permission_mode,
        )

        # 2. 原子领取任务执行权
        claimed = self.task_store.claim_task(task.task_id, user_id=user_id, worker_id=f"team:{run_id}")
        if claimed is None:
            latest = self.task_store.get_task(task.task_id, user_id=user_id)
            return TeamExecutionResult(
                status="cancelled" if latest.status == TASK_STATUS_CANCELLED else "error",
                response_text=f"任务 {task.task_id} 当前状态为 {latest.status}，无法重复领取执行。",
                task=latest,
                team_mode=effective_mode,
                stop_reason="任务不可领取或已在运行中",
            )
        rec, lease_token = claimed

        # 3. 识别可复用的已验收分支（断点/修订/单步重试不重跑已成功成员）
        existing_steps_by_id = {s.step_id: s for s in rec.steps}
        reused_member_ids: set[str] = set()
        reused_summaries: list[str] = []
        active_specs: list[MemberSpec] = []

        if rec.steps:
            # 保留已有步骤状态，补充缺失的新步骤
            merged_steps: list[TaskStep] = []
            for st in built_steps:
                old = existing_steps_by_id.get(st.step_id)
                if old is not None and old.status == STEP_STATUS_COMPLETED:
                    # 校验输入文件版本是否变更（换文件后自动失效）
                    if st.input_versions and old.input_versions and old.input_versions != st.input_versions:
                        st.status = STEP_STATUS_PENDING
                        merged_steps.append(st)
                    else:
                        merged_steps.append(old)
                elif old is not None and old.status in {STEP_STATUS_FAILED, STEP_STATUS_INVALIDATED, STEP_STATUS_PENDING}:
                    old.status = STEP_STATUS_PENDING
                    old.error_message = None
                    old.input_versions = dict(st.input_versions)
                    merged_steps.append(old)
                else:
                    merged_steps.append(st)
            final_steps = merged_steps
        else:
            final_steps = built_steps

        completed_step_ids = {s.step_id for s in final_steps if s.status == STEP_STATUS_COMPLETED}
        for spec in specs:
            if spec.step_id in completed_step_ids:
                reused_member_ids.add(spec.member_instance_id)
                prior = next(
                    (m for m in reversed(rec.member_runs) if m.step_id == spec.step_id and m.state == "completed"),
                    None,
                )
                ev_str = ", ".join(prior.evidence_refs) if prior else ""
                reused_summaries.append(
                    f"- {spec.display_name}（已完成，复用依据：{ev_str or '已有'}）：{prior.findings if prior else ''}"
                )
            else:
                active_specs.append(spec)

        # 更新任务元信息与步骤清单
        input_bindings = {
            att.id: {
                "filename": att.filename,
                "file_version": _file_sha256_prefix(Path(att.storage_path)) if Path(att.storage_path).is_file() else "unknown",
            }
            for att in attachments
        }
        rec = self.member_repo.update_task_execution_meta(
            rec.task_id,
            user_id=user_id,
            execution_kind="team_parallel" if effective_parallel else f"team_{effective_mode}",
            team_mode=effective_mode,
            route_reason=route_reason,
            input_bindings=input_bindings,
            profile_revisions=profile_revisions,
            message_run_id=run_id,
            steps_replace=final_steps,
        )

        # 登记本次尝试
        task_attempt = self.task_store.start_attempt(
            rec.task_id,
            user_id=user_id,
            run_id=run_id,
            worker_id=f"team:{run_id}",
            lease_token=lease_token,
        )
        attempt_no = task_attempt.attempt_number

        dispatcher = TeamEventDispatcher(
            run_id=run_id,
            task_id=rec.task_id,
            goal_summary=rec.original_goal,
            plan_version=rec.plan_version,
            emit_trace=emit_trace,
            emit_status=emit_status,
        )

        state = _SharedRunState(
            task_id=rec.task_id,
            user_id=user_id,
            plan_version=rec.plan_version,
            lease_token=lease_token,
            max_tool_calls=rec.budget.max_tool_calls,
            max_parallel=flags.max_parallel_readonly_members,
            allow_parallel=effective_parallel,
            task_store=self.task_store,
            member_repo=self.member_repo,
            profile_store=self.profile_store,
            dispatcher=dispatcher,
            governance_manager=self.governance_manager,
            cancellation_check=cancellation_check,
            valid_member_ids={s.member_instance_id for s in active_specs},
            existing_evidence_catalog=rec.evidence_catalog,
            existing_used_calls=rec.budget.used_tool_calls,
            project_id=rec.project_id,
            permission_mode=permission_mode,
            input_bindings=input_bindings,
        )

        # 预填计划快照事件
        dispatcher.emit_plan_snapshot(steps=[s.to_dict() for s in final_steps])

        ledger = UsageLedger(
            task_id=rec.task_id,
            run_id=run_id,
            prior_task_requests=rec.usage_ledger_requests,
        )

        def _finalize_and_persist_usage(fallback_output: Any = None) -> dict[str, Any]:
            fallback_metrics = _extract_usage_from_run_output(fallback_output) if fallback_output is not None else None
            summary = ledger.build_summary(legacy_fallback_metrics=fallback_metrics)
            try:
                self.member_repo.update_task_execution_meta(
                    rec.task_id,
                    user_id=user_id,
                    usage_ledger_requests=[e.to_dict() for e in ledger.get_cumulative_entries()],
                    usage_summary=summary,
                )
            except Exception:
                pass
            return summary

        model_factory = self._resolved_model_factory()
        spec_by_id = {s.member_instance_id: s for s in active_specs}

        # 如果所有成员步骤均已复用，只运行汇总；否则运行原生 Agno Team
        final_response_text = ""
        framework_run_id = f"team-{uuid.uuid4().hex[:12]}"
        run_output_obj: Any = None
        member_error_seen: dict[str, str] = {}

        timeout_seconds = max(30, int(getattr(rec.budget, "max_duration_seconds", 180) or 180))
        try:
            final_response_text, framework_run_id, run_output_obj = await asyncio.wait_for(
                self._execute_agno_team_pass(
                    rec=rec,
                    active_specs=active_specs,
                    spec_by_id=spec_by_id,
                    reused_summaries=reused_summaries,
                    state=state,
                    dispatcher=dispatcher,
                    model_factory=model_factory,
                    ledger=ledger,
                    pass_no=1,
                    retry_source=("task_resume" if rec.usage_ledger_requests else None),
                    effective_mode=effective_mode,
                    scenario=scenario,
                    route_reason=route_reason,
                    user_id=user_id,
                    session_id=session_id,
                    attempt_no=attempt_no,
                    emit_delta=emit_delta,
                    member_error_seen=member_error_seen,
                ),
                timeout=timeout_seconds,
            )

            # 4. S6 独立验收
            s6 = verify_team_execution_s6(
                required_specs=specs,
                reused_member_ids=reused_member_ids,
                state=state,
                final_response_text=final_response_text,
                scenario=scenario,
            )

            # 5. D.5 单失败只读分支有限自动重试（最多 1 次，已成功分支绝不重跑）
            if (
                not s6.passed
                and len(s6.failed_member_ids) == 1
                and not state.is_cancelled()
                and state.used_tool_calls < state.max_tool_calls
            ):
                failed_mid = s6.failed_member_ids[0]
                failed_spec = spec_by_id.get(failed_mid)
                # 仅对瞬态失败/异常的只读分支自动重试；安全拒绝或已取消不重试
                failed_att = state.member_attempts.get(failed_mid)
                has_security_block = any(
                    r.get("member_id") == failed_mid
                    and r.get("code") in {"cross_file_denied", "file_revoked_or_missing", "profile_disabled"}
                    for r in state.security_rejections
                )
                if (
                    failed_spec is not None
                    and not has_security_block
                    and not state.is_member_cancelled(failed_mid)
                    and (failed_att is None or failed_att.state == "failed")
                ):
                    retry_attempt_no = (failed_att.attempt_no + 1) if failed_att else 2
                    # 把本次已经成功的分支加入复用集合，绝不重跑已成功成员
                    newly_reused = set(reused_member_ids)
                    newly_reused_summaries = list(reused_summaries)
                    for other_spec in active_specs:
                        if other_spec.member_instance_id == failed_mid:
                            continue
                        other_att = state.member_attempts.get(other_spec.member_instance_id)
                        if other_att and other_att.state in {"completed", "pending_review"} and state.member_tool_hits.get(other_spec.member_instance_id, 0) > 0:
                            newly_reused.add(other_spec.member_instance_id)
                            newly_reused_summaries.append(
                                f"- {other_spec.display_name}（已验收复用，依据 {', '.join(other_att.evidence_refs)}）：{other_att.findings}"
                            )
                    # 仅重跑失败的单个分支（沿用同一 UsageLedger，绝不覆盖前序主智能体和成员记录）
                    retry_specs = [failed_spec]
                    retry_spec_by_id = {failed_spec.member_instance_id: failed_spec}
                    state.valid_member_ids = {failed_spec.member_instance_id}
                    final_response_text, framework_run_id, run_output_obj = await self._execute_agno_team_pass(
                        rec=rec,
                        active_specs=retry_specs,
                        spec_by_id=retry_spec_by_id,
                        reused_summaries=newly_reused_summaries,
                        state=state,
                        dispatcher=dispatcher,
                        model_factory=model_factory,
                        ledger=ledger,
                        pass_no=2,
                        retry_source="single_branch_retry",
                        effective_mode="coordinate",
                        scenario=scenario,
                        route_reason=f"单分支自动重试：{failed_spec.display_name}（第 {retry_attempt_no} 次尝试）",
                        user_id=user_id,
                        session_id=session_id,
                        attempt_no=retry_attempt_no,
                        emit_delta=emit_delta,
                        member_error_seen={},
                    )
                    s6 = verify_team_execution_s6(
                        required_specs=specs,
                        reused_member_ids=reused_member_ids,
                        state=state,
                        final_response_text=final_response_text,
                        scenario=scenario,
                    )

            # 检查是否在中途被取消或暂停
            if state.is_cancelled():
                usage_summary = _finalize_and_persist_usage(run_output_obj)
                latest = self.task_store.get_task(rec.task_id, user_id=user_id)
                if latest.status != TASK_STATUS_CANCELLED:
                    latest = self.task_store.cancel_task(rec.task_id, user_id=user_id, reason="用户取消协作任务")
                return TeamExecutionResult(
                    status="cancelled",
                    response_text="协作任务已取消，已保留已完成分支的证据记录。",
                    task=latest,
                    framework_run_id=framework_run_id,
                    team_mode=effective_mode,
                    member_runs=[m.to_summary_dict() for m in latest.member_runs],
                    evidence_catalog=dict(latest.evidence_catalog),
                    s6_report=s6.to_dict(),
                    usage_summary=usage_summary,
                    concurrency_telemetry={"peak_in_flight": state.peak_in_flight, "tool_timings": state.tool_timings},
                    stop_reason="用户取消协作任务",
                )

            latest_before_finish = self.task_store.get_task(rec.task_id, user_id=user_id)
            if latest_before_finish.pause_requested:
                # 在安全边界进入已暂停状态
                for spec in active_specs:
                    att = state.member_attempts.get(spec.member_instance_id)
                    if att and att.state in {"completed", "pending_review"} and state.member_tool_hits.get(spec.member_instance_id, 0) > 0:
                        att.state = "completed"
                        state.persist_attempt(att, new_evidences=state.evidence_catalog)
                        self.task_store.update_step(
                            rec.task_id,
                            user_id=user_id,
                            lease_token=lease_token,
                            step_id=spec.step_id,
                            status=STEP_STATUS_COMPLETED,
                            evidence_refs=att.evidence_refs,
                            output_summary=f"{spec.display_name} 已提交 {len(att.evidence_refs)} 条依据",
                        )
                usage_summary = _finalize_and_persist_usage(run_output_obj)
                paused_task = self.task_store.finish_task(
                    rec.task_id,
                    user_id=user_id,
                    lease_token=lease_token,
                    status=TASK_STATUS_PAUSED,
                    blocker="已在安全步骤边界暂停，可补充要求或继续执行。",
                    next_action="调整口径后点击继续",
                )
                return TeamExecutionResult(
                    status="needs_confirmation",
                    response_text="协作任务已在安全步骤暂停，已完成分支的证据已保留。",
                    task=paused_task,
                    framework_run_id=framework_run_id,
                    team_mode=effective_mode,
                    member_runs=[m.to_summary_dict() for m in paused_task.member_runs],
                    evidence_catalog=dict(paused_task.evidence_catalog),
                    s6_report=s6.to_dict(),
                    usage_summary=usage_summary,
                    concurrency_telemetry={"peak_in_flight": state.peak_in_flight, "tool_timings": state.tool_timings},
                    stop_reason="已暂停",
                )

            usage_summary = _finalize_and_persist_usage(run_output_obj)
            dispatcher.emit_verification(
                passed=s6.passed,
                summary=s6.summary,
                defects=s6.defects,
                verified_evidence_count=len(s6.verified_evidence_ids),
            )

            # 6. 按 S6 验收结果落盘步骤状态与父任务终态
            if s6.passed:
                for spec in active_specs:
                    att = state.member_attempts.get(spec.member_instance_id)
                    if att is not None:
                        att.state = "completed"
                        att.finished_at = att.finished_at or utc_now_iso()
                        state.persist_attempt(att, new_evidences=state.evidence_catalog)
                        self.task_store.update_step(
                            rec.task_id,
                            user_id=user_id,
                            lease_token=lease_token,
                            step_id=spec.step_id,
                            status=STEP_STATUS_COMPLETED,
                            tool_calls_delta=state.member_tool_hits.get(spec.member_instance_id, 0),
                            evidence_refs=att.evidence_refs,
                            output_summary=f"{spec.display_name} 已提交 {len(att.evidence_refs)} 条依据",
                        )
                        dispatcher.emit_plan_step(
                            step_id=spec.step_id,
                            title=f"{spec.display_name}核对完成",
                            status="completed",
                            assigned_member=spec.display_name,
                        )
                self.task_store.update_step(
                    rec.task_id,
                    user_id=user_id,
                    lease_token=lease_token,
                    step_id="synthesize",
                    status=STEP_STATUS_COMPLETED,
                    evidence_refs=s6.verified_evidence_ids,
                    output_summary="S6 独立验收通过，已生成可复查汇总",
                )
                dispatcher.emit_plan_step(
                    step_id="synthesize",
                    title="主智能体对照证据并汇总",
                    status="completed",
                    assigned_member="主智能体",
                    depends_on=[s.step_id for s in specs],
                )
                done_task = self.task_store.finish_task(
                    rec.task_id,
                    user_id=user_id,
                    lease_token=lease_token,
                    status=TASK_STATUS_COMPLETED,
                    expected_plan_version=state.plan_version,
                )
                return TeamExecutionResult(
                    status="success",
                    response_text=final_response_text,
                    task=done_task,
                    framework_run_id=framework_run_id,
                    team_mode=effective_mode,
                    member_runs=[m.to_summary_dict() for m in done_task.member_runs],
                    evidence_catalog=dict(done_task.evidence_catalog),
                    s6_report=s6.to_dict(),
                    usage_summary=usage_summary,
                    concurrency_telemetry={"peak_in_flight": state.peak_in_flight, "tool_timings": state.tool_timings},
                )
            else:
                # S6 失败：保留已成功分支为 completed，标记失败分支为 failed，父任务标 failed（绝不虚报 completed）
                for spec in active_specs:
                    att = state.member_attempts.get(spec.member_instance_id)
                    if spec.member_instance_id in s6.failed_member_ids:
                        if att is not None:
                            att.state = "failed"
                            att.finished_at = att.finished_at or utc_now_iso()
                            att.error_message = att.error_message or s6.summary
                            try:
                                state.persist_attempt(att, new_evidences=state.evidence_catalog)
                            except StaleWorkerError:
                                pass
                        self.task_store.update_step(
                            rec.task_id,
                            user_id=user_id,
                            lease_token=lease_token,
                            step_id=spec.step_id,
                            status=STEP_STATUS_FAILED,
                            error_message=s6.summary,
                        )
                    elif att is not None and state.member_tool_hits.get(spec.member_instance_id, 0) > 0:
                        att.state = "completed"
                        att.finished_at = att.finished_at or utc_now_iso()
                        try:
                            state.persist_attempt(att, new_evidences=state.evidence_catalog)
                        except StaleWorkerError:
                            pass
                        self.task_store.update_step(
                            rec.task_id,
                            user_id=user_id,
                            lease_token=lease_token,
                            step_id=spec.step_id,
                            status=STEP_STATUS_COMPLETED,
                            evidence_refs=att.evidence_refs,
                            output_summary=f"{spec.display_name} 已提交 {len(att.evidence_refs)} 条依据（已保留）",
                        )
                self.task_store.update_step(
                    rec.task_id,
                    user_id=user_id,
                    lease_token=lease_token,
                    step_id="synthesize",
                    status=STEP_STATUS_FAILED,
                    error_message=s6.summary,
                )
                failed_task = self.task_store.finish_task(
                    rec.task_id,
                    user_id=user_id,
                    lease_token=lease_token,
                    status=TASK_STATUS_FAILED,
                    blocker=s6.summary,
                    next_action="检查缺失资料、权限或失败分支后重试",
                    expected_plan_version=state.plan_version,
                )
                defect_lines = "\n".join(f"- {d}" for d in s6.defects)
                return TeamExecutionResult(
                    status="error",
                    response_text=f"本次协作未通过独立验收（S6），已阻断不可靠结论：\n{defect_lines}",
                    task=failed_task,
                    framework_run_id=framework_run_id,
                    team_mode=effective_mode,
                    member_runs=[m.to_summary_dict() for m in failed_task.member_runs],
                    evidence_catalog=dict(failed_task.evidence_catalog),
                    s6_report=s6.to_dict(),
                    usage_summary=usage_summary,
                    concurrency_telemetry={"peak_in_flight": state.peak_in_flight, "tool_timings": state.tool_timings},
                    stop_reason=s6.summary,
                )

        except StaleWorkerError as exc:
            usage_summary = _finalize_and_persist_usage(run_output_obj)
            latest = self.task_store.get_task(rec.task_id, user_id=user_id)
            return TeamExecutionResult(
                status="cancelled" if latest.status == TASK_STATUS_CANCELLED else "error",
                response_text=f"协作执行权已变更或成员已取消：{exc}",
                task=latest,
                framework_run_id=framework_run_id,
                team_mode=effective_mode,
                member_runs=[m.to_summary_dict() for m in latest.member_runs],
                evidence_catalog=dict(latest.evidence_catalog),
                usage_summary=usage_summary,
                concurrency_telemetry={"peak_in_flight": state.peak_in_flight, "tool_timings": state.tool_timings},
                stop_reason=str(exc),
            )
        except TimeoutError:
            logger.warning("TeamCollaborationRunner 执行超时: task_id=%s timeout_s=%s", rec.task_id, timeout_seconds)
            usage_summary = _finalize_and_persist_usage(run_output_obj)
            try:
                failed_task = self.task_store.finish_task(
                    rec.task_id,
                    user_id=user_id,
                    lease_token=lease_token,
                    status=TASK_STATUS_FAILED,
                    blocker=f"协作任务超过 {timeout_seconds} 秒未完成，已自动超时停止。",
                    next_action="可缩小范围后重试，或直接切换普通对话执行",
                )
            except Exception:
                failed_task = self.task_store.get_task(rec.task_id, user_id=user_id)
            return TeamExecutionResult(
                status="error",
                response_text=f"协作任务执行超过 {timeout_seconds} 秒未完成，已自动停止，避免页面一直卡住。请重试或简化问题。",
                task=failed_task,
                framework_run_id=framework_run_id,
                team_mode=effective_mode,
                member_runs=[m.to_summary_dict() for m in failed_task.member_runs],
                evidence_catalog=dict(failed_task.evidence_catalog),
                usage_summary=usage_summary,
                concurrency_telemetry={"peak_in_flight": state.peak_in_flight, "tool_timings": state.tool_timings},
                stop_reason=f"协作执行超时（{timeout_seconds}s）",
            )
        except Exception as exc:
            logger.exception("TeamCollaborationRunner 执行失败: task_id=%s", rec.task_id)
            usage_summary = _finalize_and_persist_usage(run_output_obj)
            try:
                failed_task = self.task_store.finish_task(
                    rec.task_id,
                    user_id=user_id,
                    lease_token=lease_token,
                    status=TASK_STATUS_FAILED,
                    blocker=f"协作执行异常：{exc}",
                    next_action="检查模型或资料后重试",
                )
            except Exception:
                failed_task = self.task_store.get_task(rec.task_id, user_id=user_id)
            return TeamExecutionResult(
                status="error",
                response_text=f"协作执行失败：{exc}",
                task=failed_task,
                framework_run_id=framework_run_id,
                team_mode=effective_mode,
                member_runs=[m.to_summary_dict() for m in failed_task.member_runs],
                evidence_catalog=dict(failed_task.evidence_catalog),
                usage_summary=usage_summary,
                concurrency_telemetry={"peak_in_flight": state.peak_in_flight, "tool_timings": state.tool_timings},
                stop_reason=str(exc),
            )

    async def _execute_agno_team_pass(
        self,
        *,
        rec: TaskRecord,
        active_specs: list[MemberSpec],
        spec_by_id: dict[str, MemberSpec],
        reused_summaries: list[str],
        state: _SharedRunState,
        dispatcher: TeamEventDispatcher,
        model_factory: ModelFactory,
        ledger: UsageLedger,
        pass_no: int,
        retry_source: str | None,
        effective_mode: str,
        scenario: str,
        route_reason: str,
        user_id: str,
        session_id: str,
        attempt_no: int,
        emit_delta: Callable[[str], None] | None,
        member_error_seen: dict[str, str],
    ) -> tuple[str, str, Any]:
        """构建并运行一次原生 Agno Team.arun，消费流式事件并持久化成员尝试。"""
        members: list[Agent] = []
        for spec in active_specs:
            # 预先创建 assigned 尝试记录，保证即使并行模式流式事件缺失也能精确关联身份
            att = state.ensure_member_attempt(spec, attempt_no=attempt_no)
            try:
                state.persist_attempt(att)
            except StaleWorkerError:
                pass
            member_tools = _build_scoped_member_tools(
                spec=spec,
                state=state,
                attachment_service=self.attachment_service,
                user_id=user_id,
                session_id=session_id,
                tool_observer=self.tool_observer,
            )
            actual_tool_names = [getattr(fn, "__name__", "") for fn in member_tools]
            telemetry_enabled = bool(self.settings.agno_telemetry) if self.settings is not None else False
            raw_member_model = model_factory(spec.member_instance_id, spec.model_ref)
            member_model = instrument_model_for_ledger(
                raw_member_model,
                ledger=ledger,
                attempt_no=attempt_no,
                pass_no=pass_no,
                member_instance_id=spec.member_instance_id,
                member_run_id_getter=lambda s=spec: (
                    state.member_attempts[s.member_instance_id].member_run_id
                    if s.member_instance_id in state.member_attempts
                    else None
                ),
                role=spec.role,
                retry_source=retry_source,
            )
            member_agent = Agent(
                id=spec.member_instance_id,
                name=spec.display_name,
                role=spec.scope_summary,
                model=member_model,
                instructions=_build_member_instructions(
                    spec,
                    scenario,
                    rec.active_requirements,
                    effective_tools=actual_tool_names,
                ),
                tools=member_tools,
                tool_hooks=[_build_async_member_hook(spec, state)],
                add_history_to_context=False,
                update_memory_on_run=False,
                enable_agentic_memory=False,
                markdown=False,
                telemetry=telemetry_enabled,
            )
            members.append(member_agent)

        coord_profile = self.profile_store.get_profile("coordinator")
        parallel_semaphore = asyncio.Semaphore(state.max_parallel)
        agno_mode = TeamMode.tasks if effective_mode == "tasks" else TeamMode.coordinate
        raw_coord_model = model_factory("coordinator", coord_profile.model_ref)
        coord_model = instrument_model_for_ledger(
            raw_coord_model,
            ledger=ledger,
            attempt_no=attempt_no,
            pass_no=pass_no,
            member_instance_id="coordinator",
            member_run_id_getter=lambda: state.framework_run_id,
            role="coordinator",
            retry_source=retry_source,
        )
        team = Team(
            id=f"team-{rec.task_id}",
            name="Harness 协作主控",
            mode=agno_mode,
            members=members,
            model=coord_model,
            instructions=_build_coordinator_instructions(
                specs=active_specs,
                team_mode=effective_mode,
                scenario=scenario,
                reused_summaries=reused_summaries,
                active_requirements=rec.active_requirements,
            ),
            tool_hooks=[
                _build_async_team_hook(
                    state=state,
                    spec_by_id=spec_by_id,
                    parallel_semaphore=parallel_semaphore,
                )
            ],
            max_iterations=4,
            session_id=f"team-{rec.task_id}-v{rec.plan_version}-a{attempt_no}",
            share_member_interactions=False,
            add_team_history_to_members=False,
            add_history_to_context=False,
            update_memory_on_run=False,
            enable_agentic_memory=False,
            store_member_responses=True,
            stream_member_events=True,
            markdown=True,
            telemetry=bool(self.settings.agno_telemetry) if self.settings is not None else False,
        )

        # 构建仅含受控别名与职责的主提示（绝不把全部附件正文或跨成员私密内容塞进 Team 提示）
        prompt_parts = [f"用户目标：{rec.original_goal}"]
        if rec.active_requirements and rec.active_requirements != [rec.original_goal]:
            prompt_parts.append("补充口径：" + "；".join(rec.active_requirements))
        team_prompt = "\n".join(prompt_parts)

        framework_run_id = f"team-{uuid.uuid4().hex[:12]}"
        content_chunks: list[str] = []
        final_output: Any = None
        final_completed_seen = False

        async for event in team.arun(
            team_prompt,
            stream=True,
            stream_events=True,
            yield_run_output=True,
        ):
            event_name = str(getattr(event, "event", None) or type(event).__name__)

            # 1. Team 启动与迭代
            if event_name == "TeamRunStarted":
                framework_run_id = str(getattr(event, "run_id", None) or framework_run_id)
                state.framework_run_id = framework_run_id
                try:
                    self.task_store.record_framework_run(
                        rec.task_id,
                        user_id=user_id,
                        lease_token=state.lease_token,
                        framework_run_id=framework_run_id,
                    )
                except Exception:
                    pass
                dispatcher.emit_team_started(
                    framework_run_id=framework_run_id,
                    team_mode=effective_mode,
                    route_reason=route_reason,
                )
                continue

            if event_name == "TeamTaskIterationStarted":
                iteration = int(getattr(event, "iteration", 1) or 1)
                dispatcher.emit_plan_iteration(iteration=iteration, framework_run_id=framework_run_id)
                continue

            # 2. TeamMode.tasks 任务清单事件
            if event_name in {"TeamTaskCreated", "TeamTaskUpdated"}:
                ftid = str(getattr(event, "task_id", "") or "")
                ftitle = str(getattr(event, "title", "") or ftid or "协作子任务")
                fstatus = str(getattr(event, "status", "pending") or "pending")
                assignee = str(getattr(event, "assignee", "") or "")
                depends = list(getattr(event, "depends_on", None) or [])
                if ftid:
                    state.dynamic_tasks[ftid] = {
                        "task_id": ftid,
                        "title": ftitle,
                        "status": fstatus,
                        "assignee": assignee,
                        "depends_on": depends,
                    }
                spec = spec_by_id.get(assignee)
                step_id = spec.step_id if spec else (ftid or "dynamic")
                dispatcher.emit_plan_step(
                    step_id=step_id,
                    title=ftitle,
                    status="completed" if fstatus == "completed" else ("running" if fstatus == "in_progress" else "pending"),
                    assigned_member=spec.display_name if spec else assignee,
                    depends_on=depends,
                    framework_task_id=ftid or None,
                )
                continue

            if event_name == "TeamTaskStateUpdated":
                raw_tasks = getattr(event, "tasks", None) or []
                snap_steps = []
                for t in raw_tasks:
                    tid = str(getattr(t, "id", None) or (t.get("id") if isinstance(t, dict) else ""))
                    title = str(getattr(t, "title", None) or (t.get("title") if isinstance(t, dict) else tid))
                    st = str(getattr(t, "status", None) or (t.get("status") if isinstance(t, dict) else "pending"))
                    asg = str(getattr(t, "assignee", None) or (t.get("assignee") if isinstance(t, dict) else ""))
                    deps = list(getattr(t, "depends_on", None) or (t.get("depends_on") if isinstance(t, dict) else []) or [])
                    if tid:
                        state.dynamic_tasks[tid] = {
                            "task_id": tid,
                            "title": title,
                            "status": st,
                            "assignee": asg,
                            "depends_on": deps,
                        }
                    snap_steps.append({"step_id": tid, "title": title, "status": st, "assigned_member": asg, "depends_on": deps})
                if snap_steps:
                    dispatcher.emit_plan_snapshot(steps=snap_steps)
                continue

            # 3. 委派工具开始 -> emit member_assigned
            if event_name == "TeamToolCallStarted":
                tool_obj = getattr(event, "tool", None)
                tname = str(getattr(tool_obj, "tool_name", "") or "")
                targs = getattr(tool_obj, "tool_args", None) or {}
                if tname in {"delegate_task_to_member", "execute_task"}:
                    mid = str(targs.get("member_id") or "").strip()
                    spec = spec_by_id.get(mid)
                    if spec is not None:
                        att = state.ensure_member_attempt(spec, attempt_no=attempt_no, framework_task_id=targs.get("task_id"))
                        att.parent_framework_run_id = framework_run_id
                        dispatcher.emit_member_assigned(
                            step_id=spec.step_id,
                            member_instance_id=spec.member_instance_id,
                            member_run_id=att.member_run_id,
                            display_name=spec.display_name,
                            role=spec.role,
                            profile_id=spec.profile_id,
                            profile_revision=spec.profile_revision,
                            attempt_no=att.attempt_no,
                            scope_summary=spec.scope_summary,
                            framework_task_id=att.framework_task_id,
                        )
                continue

            # 4. 成员自身运行事件（注意：成员 RunCompleted 绝不结束父流）
            if event_name == "RunStarted":
                aid = str(getattr(event, "agent_id", "") or "")
                spec = spec_by_id.get(aid)
                if spec is not None:
                    m_run_id = str(getattr(event, "run_id", "") or "") or None
                    att = state.ensure_member_attempt(spec, attempt_no=attempt_no, member_run_id=m_run_id)
                    att.parent_framework_run_id = str(getattr(event, "parent_run_id", None) or framework_run_id)
                    att.state = "running"
                    att.started_at = att.started_at or utc_now_iso()
                    try:
                        state.persist_attempt(att)
                    except StaleWorkerError:
                        pass
                    dispatcher.emit_member_started(
                        step_id=spec.step_id,
                        member_instance_id=spec.member_instance_id,
                        member_run_id=att.member_run_id,
                        display_name=spec.display_name,
                        role=spec.role,
                        attempt_no=att.attempt_no,
                        scope_summary=spec.scope_summary,
                    )
                continue

            if event_name in {"RunCompleted", "RunError", "RunCancelled"}:
                aid = str(getattr(event, "agent_id", "") or "")
                spec = spec_by_id.get(aid)
                if spec is not None:
                    att = state.ensure_member_attempt(spec, attempt_no=attempt_no, member_run_id=str(getattr(event, "run_id", "") or "") or None)
                    att.finished_at = utc_now_iso()
                    if event_name == "RunCompleted":
                        raw_content = str(getattr(event, "content", "") or "")
                        findings, ev_refs, missing, _ = _parse_member_output(raw_content)
                        att.findings = findings
                        for er in ev_refs:
                            if er not in att.evidence_refs:
                                att.evidence_refs.append(er)
                        att.missing = missing
                        att.state = "pending_review"
                    elif event_name == "RunCancelled":
                        att.state = "cancelled"
                        att.error_message = "成员运行已取消"
                    else:
                        err_msg = str(getattr(event, "content", "") or getattr(event, "error", "") or "成员执行错误")
                        att.state = "failed"
                        att.error_message = err_msg
                        member_error_seen[aid] = err_msg
                    att.usage = ledger.build_member_usage(spec.member_instance_id, attempt_no=attempt_no)
                    try:
                        state.persist_attempt(att, new_evidences=state.evidence_catalog)
                    except StaleWorkerError:
                        pass
                    dispatcher.emit_member_result(
                        step_id=spec.step_id,
                        member_instance_id=spec.member_instance_id,
                        member_run_id=att.member_run_id,
                        display_name=spec.display_name,
                        role=spec.role,
                        attempt_no=att.attempt_no,
                        state=att.state,
                        summary=f"发现 {len(att.findings)} 条，依据 {len(att.evidence_refs)} 条",
                        evidence_refs=att.evidence_refs,
                        missing=att.missing,
                        usage=att.usage,
                        error_message=att.error_message,
                    )
                continue

            # 5. 父级流式正文（成员的 RunContent 不并入父回答！）
            if event_name == "TeamRunContent":
                chunk = str(getattr(event, "content", "") or "")
                if chunk:
                    content_chunks.append(chunk)
                    if emit_delta is not None:
                        emit_delta(chunk)
                continue

            # 6. TeamRunCompleted / TeamRunOutput（去重收尾并补齐并行模式下未流式推送的 member_responses）
            if event_name == "TeamRunCompleted":
                if not final_completed_seen:
                    final_completed_seen = True
                    content = str(getattr(event, "content", "") or "")
                    if content and not content_chunks:
                        content_chunks.append(content)
                continue

            if hasattr(event, "member_responses"):
                final_output = event
                if getattr(event, "run_id", None):
                    framework_run_id = str(event.run_id)
                if getattr(event, "content", None) and not content_chunks:
                    content_chunks.append(str(event.content))
                # 补齐并行执行（Agno 2.7.3 execute_tasks_parallel 使用 stream=False）产生的 member_responses
                for mr in getattr(event, "member_responses", None) or []:
                    aid = str(getattr(mr, "agent_id", "") or "")
                    spec = spec_by_id.get(aid)
                    if spec is None:
                        continue
                    mr_run_id = str(getattr(mr, "run_id", "") or "") or None
                    att = state.ensure_member_attempt(spec, attempt_no=attempt_no, member_run_id=mr_run_id)
                    att.parent_framework_run_id = str(getattr(mr, "parent_run_id", None) or framework_run_id)
                    att.model_id = str(getattr(mr, "model", None) or spec.model_ref)
                    member_ledger_usage = ledger.build_member_usage(spec.member_instance_id, attempt_no=attempt_no)
                    att.usage = (
                        member_ledger_usage
                        if member_ledger_usage.get("total_request_count", 0) > 0
                        else _extract_usage_from_run_output(mr)
                    )
                    mr_status = str(getattr(mr, "status", "") or "").lower()
                    mr_content = str(getattr(mr, "content", "") or "")
                    if "error" in mr_status or "fail" in mr_status:
                        att.state = "failed"
                        att.error_message = mr_content or "成员执行失败"
                    elif "cancel" in mr_status:
                        att.state = "cancelled"
                    elif att.state in {"assigned", "running"}:
                        findings, ev_refs, missing, _ = _parse_member_output(mr_content)
                        att.findings = findings
                        for er in ev_refs:
                            if er not in att.evidence_refs:
                                att.evidence_refs.append(er)
                        att.missing = missing
                        att.state = "pending_review"
                        att.started_at = att.started_at or utc_now_iso()
                        att.finished_at = att.finished_at or utc_now_iso()
                        dispatcher.emit_member_result(
                            step_id=spec.step_id,
                            member_instance_id=spec.member_instance_id,
                            member_run_id=att.member_run_id,
                            display_name=spec.display_name,
                            role=spec.role,
                            attempt_no=att.attempt_no,
                            state=att.state,
                            summary=f"发现 {len(att.findings)} 条，依据 {len(att.evidence_refs)} 条（执行完成后补齐）",
                            evidence_refs=att.evidence_refs,
                            missing=att.missing,
                            usage=att.usage,
                            error_message=att.error_message,
                        )
                    try:
                        state.persist_attempt(att, new_evidences=state.evidence_catalog)
                    except StaleWorkerError:
                        pass

        final_text = "".join(content_chunks).strip()
        if not final_text and final_output is not None:
            final_text = str(getattr(final_output, "content", "") or "").strip()
        return final_text, framework_run_id, final_output
