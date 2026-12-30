"""Phase C · 统一任务路由与执行模式判定服务。

严格遵循方案第 4 节 C.1 / C.2 判定顺序：
1. 已有 task_id -> 按服务端已存 execution_kind 继续；
2. 显式 `/skill` -> 保持原 Skill 路径；
3. 用户显式 `execution_preference="single"` -> 强制单智能体（禁止自动拉起团队）；
4. 固定业务流程（两期月报差额 Excel） -> 原 4 步 MonthlyReportWorkflow；
5. 明确问候、短问答、解释术语、解释配置 -> 快速单智能体路径（额外规划调用为 0）；
6. 显式 `execution_preference="team"` 或多材料比对/代码目录审阅/多表异常分析 -> 路由至原生 Agno Team
   （`coordinate` / `tasks` / 条件 `parallel`），缺少必要输入时返回 `needs_input` 而非强行盲跑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any

from daily_agent.attachment_service import AttachmentRecord
from daily_agent.services.runtime_capabilities import CollaborationFeatureFlags
from daily_agent.workflows.monthly_report_workflow import should_plan_complex_task


def is_supported_monthly_report_query(query: str) -> bool:
    text = str(query or "").strip()
    if not should_plan_complex_task(text) or re.search(
        r"什么是|是什么|如何|怎么|不要.*差额|不计算|不算差额|仅列|只列|工作表名称|只.*表名|发邮件|发送到|外发|生成.*(?:PDF|Word|PPT)|同比率|环比率",
        text,
    ):
        return False
    return bool(
        re.search(r"月报|两期|两份.*(?:工作簿|表格|Excel)", text, re.I)
        and re.search(r"差额|对比|比较|比对|变化|[AB]\s*减", text, re.I)
    )


_SIMPLE_GREETING_RE = re.compile(
    r"^(你好|您好|hi|hello|hey|早上好|上午好|下午好|晚上好|谢谢|感谢|你是谁|介绍一下你自己|在吗)[！!。.?？\s]*$",
    re.I,
)
_META_CAPABILITY_QUESTION_RE = re.compile(
    r"^(?:你|你们|系统|平台)?(?:能|可以|支持|会|有)(?:不能|否|吗|用|开启|启用)?.*(?:多智能体|子智能体|智能体协作|团队协作|工具|技能|功能).{0,8}[?？吗呢呀]?$",
    re.I,
)
_EXPLAIN_ONLY_RE = re.compile(
    r"(什么是|是什么|解释一下|只解释|仅解释|解释.*(?:术语|概念|配置)|翻译|润色|总结这一段|仅列|只列.*(?:表名|工作表))",
    re.I,
)
_MULTI_DOC_COMPARE_RE = re.compile(
    r"(分别核对|核对|对比|比对|对照|找矛盾|冲突|差异|分歧|不一致|更正公告|合同.*纪要|纪要.*合同|多份材料|两份材料|三份)",
    re.I,
)
_DOC_FILE_HINT_RE = re.compile(
    r"(合同|纪要|材料|文件|附件|PDF|文档|报价单|公告)",
    re.I,
)
_CODE_REVIEW_RE = re.compile(
    r"(代码目录|审阅.*代码|代码审阅|接口定义.*调用|调用端.*定义|字段名不一致|检查.*代码|源码.*审阅)",
    re.I,
)
_DATA_ANOMALY_RE = re.compile(
    r"(订单.*退款|退款.*订单|业务表|查异常|异常定位|关联.*净额|按订单号关联|多份数据|交叉核对.*数据)",
    re.I,
)
_COMPLEX_MULTI_ANGLE_RE = re.compile(
    r"(多视角|多角度|正反两面|利弊.*风险|优缺点.*风险|全面调研|深度调研|深度分析|技术选型|方案评审|架构.*(?:成本|安全|风险)|"
    r"从.*(?:角度|视角|维度).*(?:分析|评估|对比|评审)|"
    r"(?:对比|比较).*(?:优缺点|方案|架构|框架|选型)|"
    r"(?:用|启动|拉起).*(?:多智能体|子智能体).*(?:分析|调研|评审|对比|评估|检查))",
    re.I,
)


@dataclass(frozen=True)
class RouteDecision:
    """统一路由输出。"""

    route: str  # single | workflow | team | needs_input | error
    execution_kind: str = "single"  # single | workflow | team_coordinate | team_tasks | team_parallel
    team_mode: str | None = None  # coordinate | tasks | None
    scenario: str = "general"  # doc_compare | multi_doc_contradiction | code_review | data_anomaly | general
    reason: str = ""
    missing_info: list[str] = field(default_factory=list)
    use_parallel: bool = False
    planning_model_calls: int = 0


def classify_chat_request(
    *,
    query: str,
    attachments: list[AttachmentRecord],
    execution_preference: str = "auto",
    profile_id: str | None = None,
    flags: CollaborationFeatureFlags | None = None,
    code_directory: Path | None = None,
    has_existing_task: bool = False,
) -> RouteDecision:
    """对新聊天请求做出确定性、零额外规划开销的路由判定。"""
    resolved_flags = flags or CollaborationFeatureFlags.from_runtime_config()
    text = str(query or "").strip()

    if not text or text.startswith("/"):
        return RouteDecision(route="single", execution_kind="single", reason="显式技能或空输入沿用原处理路径")

    if has_existing_task:
        return RouteDecision(route="single", execution_kind="existing_task", reason="按已有任务记录的执行方式继续")

    # 用户明确要求单智能体时禁止自动拉起团队
    if execution_preference == "single":
        return RouteDecision(
            route="single",
            execution_kind="single",
            reason="用户选择了单智能体模式，不启动多成员协作",
        )

    # 固定月报业务流优先（绝不把“只列工作表名”或订单/退款误判成月报）
    if is_supported_monthly_report_query(text) and not _DATA_ANOMALY_RE.search(text):
        return RouteDecision(
            route="workflow",
            execution_kind="workflow",
            scenario="monthly_report",
            reason="识别为固定两期月报差额流程，交由原生四步 Workflow 处理",
        )

    # 明确点名单个角色且不是多文件协作
    if profile_id and execution_preference != "team":
        return RouteDecision(
            route="single",
            execution_kind="single",
            reason=f"已点名角色 {profile_id}，直接由受限单智能体处理",
        )

    # 简单问候 / 平台能力询问 / 纯术语或配置解释 -> 快速单智能体路径（额外规划调用为 0）
    if execution_preference == "auto" and (
        _SIMPLE_GREETING_RE.match(text)
        or _META_CAPABILITY_QUESTION_RE.match(text)
        or (_EXPLAIN_ONLY_RE.search(text) and not _MULTI_DOC_COMPARE_RE.search(text) and not _COMPLEX_MULTI_ANGLE_RE.search(text))
    ):
        return RouteDecision(
            route="single",
            execution_kind="single",
            reason="简单问答、能力咨询或单一解释请求，保持单智能体直答（0 额外规划调用）",
        )

    # 判断是否应进入多智能体协作
    pdf_or_doc_files = [
        a for a in attachments if Path(a.filename).suffix.lower() in {".pdf", ".txt", ".md", ".docx"}
    ]
    excel_or_csv_files = [
        a for a in attachments if Path(a.filename).suffix.lower() in {".xlsx", ".xlsm", ".csv"}
    ]

    wants_code_review = bool(_CODE_REVIEW_RE.search(text))
    wants_data_anomaly = bool(_DATA_ANOMALY_RE.search(text))
    wants_doc_compare = bool(_MULTI_DOC_COMPARE_RE.search(text))
    wants_doc_files = bool(_DOC_FILE_HINT_RE.search(text))
    wants_complex_research = bool(
        len(text) >= 14
        and _COMPLEX_MULTI_ANGLE_RE.search(text)
        and not _META_CAPABILITY_QUESTION_RE.match(text)
    )
    explicit_team = execution_preference == "team"

    if not explicit_team and not resolved_flags.auto_routing:
        return RouteDecision(
            route="single",
            execution_kind="single",
            reason="自动协作路由已关闭，保持单智能体模式",
        )

    # 场景 1：显式协作、多材料核对、代码审阅、多表异常，或复杂多视角调研/方案评审
    if explicit_team or wants_doc_compare or wants_code_review or wants_data_anomaly or wants_complex_research:
        if not resolved_flags.team_collaboration:
            if explicit_team:
                return RouteDecision(
                    route="error",
                    execution_kind="single",
                    reason="当前服务未开启多智能体协作（管理员已关闭 team_collaboration 开关）。",
                )
            return RouteDecision(
                route="single",
                execution_kind="single",
                reason="当前服务未开启多智能体协作，已安全回退单智能体",
            )

        # 代码目录审阅（C 类任务 2）
        if wants_code_review:
            if code_directory is None and len(attachments) < 2:
                return RouteDecision(
                    route="needs_input",
                    execution_kind="team_tasks",
                    team_mode="tasks",
                    scenario="code_review",
                    reason="审阅代码目录需要已授权的源码目录或至少 2 份源码/配置附件。",
                    missing_info=["请提供已授权的代码目录或上传接口定义、调用端与配置文件"],
                )
            mode = "tasks" if resolved_flags.task_planning else "coordinate"
            use_parallel = bool(mode == "tasks" and resolved_flags.parallel_readonly)
            return RouteDecision(
                route="team",
                execution_kind="team_parallel" if use_parallel else (f"team_{mode}"),
                team_mode=mode,
                scenario="code_review",
                reason="识别为授权代码目录多文件审阅，拆分为定义/调用核对与带行号汇总",
                use_parallel=use_parallel,
            )

        # 多业务表异常分析（C 类任务 3，如订单与退款关联，不走月报相减）
        if wants_data_anomaly:
            if len(excel_or_csv_files) < 2 and len(attachments) < 2:
                return RouteDecision(
                    route="needs_input",
                    execution_kind="team_tasks",
                    team_mode="tasks",
                    scenario="data_anomaly",
                    reason="多表业务异常分析需要至少 2 份数据表格附件（如订单表与退款表）。",
                    missing_info=["请上传至少 2 份需要关联核对的业务数据表（.xlsx / .csv）"],
                )
            mode = "tasks" if resolved_flags.task_planning else "coordinate"
            use_parallel = bool(mode == "tasks" and resolved_flags.parallel_readonly)
            return RouteDecision(
                route="team",
                execution_kind="team_parallel" if use_parallel else (f"team_{mode}"),
                team_mode=mode,
                scenario="data_anomaly",
                reason="识别为多业务表关联与异常定位任务，交由数据分析成员分工提取并按主键关联汇总",
                use_parallel=use_parallel,
            )

        # 无附件（或不足 2 份附件）时的复杂多视角调研 / 方案评审 -> 自动启用资料检索员 + 独立审查员协作
        if len(attachments) < 2 and wants_complex_research and not (wants_doc_compare and wants_doc_files):
            return RouteDecision(
                route="team",
                execution_kind="team_coordinate",
                team_mode="coordinate",
                scenario="general_research_review",
                reason="识别为复杂多视角分析/方案评审任务，自动委派资料检索员与独立审查员分工核验并综合答复",
                use_parallel=False,
            )

        # 文档对比 / 三份材料矛盾排查（B & C 类任务 1）
        if len(attachments) < 2:
            if explicit_team or (wants_doc_compare and wants_doc_files):
                return RouteDecision(
                    route="needs_input",
                    execution_kind="team_coordinate",
                    team_mode="coordinate",
                    scenario="doc_compare",
                    reason="多材料协作核对需要至少 2 份已上传资料，当前附件数量不足。",
                    missing_info=["请至少上传 2 份需要对照核对的资料文件（如合同.pdf 与 验收纪要.pdf）"],
                )
            return RouteDecision(route="single", execution_kind="single", reason="仅一份资料且无多角色需求，走单智能体")

        # 3 份以上材料或明确提到更正公告/矛盾 -> TeamMode.tasks 动态规划；2 份 PDF 核对 -> coordinate（或 tasks）
        if len(attachments) >= 3 or re.search(r"更正公告|矛盾|生效日期|计划|拆解|先后", text):
            mode = "tasks" if resolved_flags.task_planning else "coordinate"
            use_parallel = bool(mode == "tasks" and resolved_flags.parallel_readonly)
            return RouteDecision(
                route="team",
                execution_kind="team_parallel" if use_parallel else f"team_{mode}",
                team_mode=mode,
                scenario="multi_doc_contradiction",
                reason="多份项目材料矛盾排查需要依赖规划与逐源核证，采用原生 Agno Team 任务模式",
                use_parallel=use_parallel,
            )

        return RouteDecision(
            route="team",
            execution_kind="team_coordinate",
            team_mode="coordinate",
            scenario="doc_compare",
            reason="检测到两份待核对资料，启动原生 Agno Team 顺序多成员协作核对",
            use_parallel=False,
        )

    return RouteDecision(
        route="single",
        execution_kind="single",
        reason="常规任务保持单智能体执行",
    )
