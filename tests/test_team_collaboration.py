"""Phase A–F 原生 Agno Team 协作、通用规划、并发恢复、角色管理与工作台契约测试。

覆盖核心验证项：
- Phase A (V01): /runtime/capabilities 版本标识、能力协商、开关回退、与 /governance/dashboard 一致；
- Phase B (§2.2 + §1.1 + V02): 异步钩子反例 vs 修复、两份多页 PDF 合同/纪要 3 组对照用例、
  /ask 与 /ask/stream 一致性、client_request_id 幂等去重与 409 冲突、越权/撤权/空输出/伪造引用拦截；
- Phase C (V03 + V06): 统一路由（问候 0 规划调用、术语解释单 Agent、月报 4 步 Workflow、
  三份材料矛盾、代码目录带行号审阅、订单/退款关联异常）、DAG 环/未知成员拦截、计划修订 plan_version 递增；
- Phase D (V04 + V05 + V06): 同步屏障实测真实并发时间重叠与并发峰值=2、超批(>2)拒绝拆批、
  单失败只读分支有限自动重试（已成功分支不重跑）、单成员取消与迟到写回拦截；
- Phase E (V08): /agent-profiles 复制、限制工具并验证下次真实模型可见工具定义、停用即阻断、回滚、试运行、权限隔离；
- Phase F (V09): Agno 2.7.3 AgentOS 兼容矩阵真实探测。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

from agno.agent import Agent
from agno.models.base import Model
from agno.models.response import ModelResponse
from agno.team import Team, TeamMode
from agno.tools.decorator import tool
from fastapi.testclient import TestClient
import pytest

from daily_agent.api import create_app
from daily_agent.artifact_service import ArtifactService
from daily_agent.attachment_service import AttachmentService
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.project_space import ProjectSpaceStore
from daily_agent.services.agent_profiles import AgentProfileStore
from daily_agent.services.agentos_compat import probe_agentos_compatibility
from daily_agent.services.runtime_capabilities import CollaborationFeatureFlags
from daily_agent.services.task_routing import classify_chat_request
from daily_agent.services.team_runner import TeamCollaborationRunner
from daily_agent.task_store import StaleWorkerError, TaskStore
from daily_agent.tool_governance import ToolGovernanceManager


# ---------------------------------------------------------------------------
# 辅助：生成带文字层的真实多页 PDF（pypdf.PdfReader 可逐页 extract_text）
# ---------------------------------------------------------------------------

def _build_multipage_pdf(pages: list[str]) -> bytes:
    """构造标准 1.4 多页 PDF，使用内置 Helvetica 字体，pypdf 可精确逐页提取文本。"""
    objects: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Font
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    page_obj_nums = [4 + i * 2 for i in range(len(pages))]
    kids = " ".join(f"{n} 0 R" for n in page_obj_nums)
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>\nendobj\n".encode("ascii"))
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

    for idx, text in enumerate(pages):
        p_num = 4 + idx * 2
        c_num = p_num + 1
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1", errors="replace")
        objects.append(
            f"{p_num} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {c_num} 0 R >>\nendobj\n".encode("ascii")
        )
        objects.append(
            f"{c_num} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


# ---------------------------------------------------------------------------
# 辅助：离线脚本 Agno Model（可记录实际下发给模型的工具定义与消息）
# ---------------------------------------------------------------------------

class ScriptedTeamModel(Model):
    """驱动真实 Agno Team / Agent.arun 的确定性测试模型，并捕获工具定义与工具返回。"""

    def __init__(self, model_id: str, handler):
        super().__init__(id=model_id)
        self._handler = handler
        self.turn_index = 0
        self.captured_tool_names: list[list[str]] = []
        self.captured_messages: list[list[dict[str, Any]]] = []

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        messages = kwargs.get("messages") or (args[0] if args else [])
        tools = kwargs.get("tools") or []
        tool_names = [
            t.get("function", {}).get("name")
            for t in tools
            if isinstance(t, dict) and isinstance(t.get("function"), dict)
        ]
        self.captured_tool_names.append([str(n) for n in tool_names if n])
        msg_dicts = [
            {"role": str(getattr(m, "role", "")), "content": str(getattr(m, "content", "") or "")}
            for m in messages
        ]
        self.captured_messages.append(msg_dicts)
        idx = self.turn_index
        self.turn_index += 1
        decision = self._handler(idx, msg_dicts, tool_names)
        if decision.get("tool_calls"):
            formatted = [
                {
                    "id": str(c.get("id") or f"call-{idx}-{i}"),
                    "type": "function",
                    "function": {
                        "name": str(c["name"]),
                        "arguments": json.dumps(c.get("arguments") or {}, ensure_ascii=False),
                    },
                }
                for i, c in enumerate(decision["tool_calls"], start=1)
            ]
            return ModelResponse(tool_calls=formatted)
        return ModelResponse(content=str(decision.get("content") or ""))

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return self.invoke(*args, **kwargs)

    def invoke_stream(self, *args: Any, **kwargs: Any):
        yield self.invoke(*args, **kwargs)

    async def ainvoke_stream(self, *args: Any, **kwargs: Any):
        yield self.invoke(*args, **kwargs)

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


# ---------------------------------------------------------------------------
# 辅助：隔离内存服务替身（零 MySQL 依赖，完全测试真实 HTTP 路由与落盘）
# ---------------------------------------------------------------------------

class _MemAuthService:
    def __init__(self, users: dict[str, AuthenticatedUser]) -> None:
        self.users = users
        self.store = SimpleNamespace()

    def init_schema(self) -> None:
        pass

    def authenticate(self, token: str | None) -> AuthenticatedUser | None:
        return self.users.get(token or "")

    def get_user_by_token(self, token: str) -> AuthenticatedUser | None:
        return self.users.get(token)

    def authenticate_session(self, token: str) -> AuthenticatedUser | None:
        return self.users.get(token)


class _MemRunLifecycle:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.cancelled: set[str] = set()

    def start_run(self, *, run_id: str, user_id: str, session_id: str, query_text: str, **kw: Any) -> None:
        self.runs[run_id] = {"run_id": run_id, "user_id": user_id, "session_id": session_id, "status": "running", "query": query_text}
        self.events[run_id] = []

    def record_event(self, event: Any) -> None:
        self.events.setdefault(event.run_id, []).append(event.to_dict())

    def schedule_event(self, event: Any) -> None:
        self.record_event(event)

    def bind_cancel_notifier(self, **kw: Any) -> None:
        pass

    def is_cancel_requested(self, run_id: str, user_id: str | None = None) -> bool:
        return run_id in self.cancelled

    def request_cancel(self, *, run_id: str, user_id: str) -> dict[str, Any] | None:
        if run_id not in self.runs or self.runs[run_id]["user_id"] != user_id:
            return None
        self.cancelled.add(run_id)
        return {"run_id": run_id, "status": "cancel_requested"}

    def complete_run(self, *, run_id: str, user_id: str, result: dict[str, Any], terminal_event_factory: Any):
        status = result.get("status", "success")
        ev_type = "run_cancelled" if status == "cancelled" else "run_completed"
        ev = terminal_event_factory(ev_type, result)
        self.record_event(ev)
        self.runs[run_id]["status"] = status
        return result, ev

    def fail_run(self, *, run_id: str, user_id: str, error_payload: dict[str, Any], terminal_event: Any) -> None:
        self.record_event(terminal_event)
        self.runs[run_id]["status"] = "error"

    def shutdown_event_writer(self) -> None:
        pass


class _StubAskService:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def run(self, **kwargs: Any):
        self.calls.append(str(kwargs.get("query") or ""))
        return SimpleNamespace(
            status="success",
            response_text=f"单智能体直答：{kwargs.get('query')}",
            execution_source="agent_loop",
            stop_reason="completed",
            missing_info=[],
            plan=None,
            observations=[],
            extracted_memories=[],
            trace=[],
            prompt_snapshot=None,
            model_requests=[],
            citation_bundle=None,
            usage=None,
            execution=SimpleNamespace(status="success", response_text=f"单智能体追答：{kwargs.get('query')}"),
        )


def _make_user(uid: str, *, is_owner: bool = False, role: str = "member") -> AuthenticatedUser:
    return AuthenticatedUser(
        id=uid,
        email=f"{uid}@test.local",
        display_name=uid,
        role="owner" if is_owner else role,
        status="active",
    )


def _create_isolated_app(
    tmp_path: Path,
    *,
    model_factory=None,
    flags: CollaborationFeatureFlags | None = None,
    tool_observer=None,
):
    owner = _make_user("owner-1", is_owner=True)
    member = _make_user("member-1", is_owner=False, role="member")
    auth = _MemAuthService({"tok-owner": owner, "tok-member": member})
    task_store = TaskStore(root=tmp_path / "tasks")
    att_service = AttachmentService(root=tmp_path / "attachments")
    art_service = ArtifactService(root=tmp_path / "artifacts", workspace_root=tmp_path / "workspace")
    proj_store = ProjectSpaceStore(root=tmp_path / "projects")
    profile_store = AgentProfileStore(root=tmp_path / "profiles")
    gov = ToolGovernanceManager()
    life = _MemRunLifecycle()
    ask_stub = _StubAskService()

    team_runner = TeamCollaborationRunner(
        task_store=task_store,
        attachment_service=att_service,
        profile_store=profile_store,
        governance_manager=gov,
        flags=flags,
        model_factory=model_factory,
        tool_observer=tool_observer,
    )

    noop = SimpleNamespace(
        list_runs=lambda **k: {"items": [], "total": 0, "limit": 20, "offset": 0},
        get_run=lambda **k: None,
        list_sessions=lambda **k: {"items": [], "total": 0, "limit": 20, "offset": 0},
        get_session_detail=lambda **k: {"session_id": k.get("session_id", ""), "messages": [], "summary": None, "context_observation": None},
        list_history=lambda **k: [],
        list_preferences=lambda **k: [],
        run_checks=lambda: [],
        list_skills=lambda: [],
        list_tools=lambda: [],
        list_servers=lambda: [],
        list_connections=lambda: [],
        connect_enabled_servers=lambda: None,
        adopt_legacy_mysql_servers=lambda: None,
    )
    app = create_app(
        ask_service=ask_stub,
        planning_service=noop,
        history_service=noop,
        preference_service=noop,
        health_service=noop,
        scheduler_service=noop,
        report_service=noop,
        conversation_service=noop,
        skill_catalog_service=noop,
        model_config_service=noop,
        run_service=noop,
        run_lifecycle_service=life,
        tool_service=noop,
        mcp_service=noop,
        database_connection_service=noop,
        attachment_service=att_service,
        artifact_service=art_service,
        auth_service=auth,
        task_store=task_store,
        project_store=proj_store,
        profile_store=profile_store,
        collaboration_flags=flags,
        team_runner=team_runner,
        automation_executor_enabled=False,
    )
    return SimpleNamespace(
        app=app,
        client=TestClient(app),
        owner=owner,
        member=member,
        task_store=task_store,
        att_service=att_service,
        profile_store=profile_store,
        life=life,
        ask_stub=ask_stub,
        team_runner=team_runner,
    )


def _headers(token: str = "tok-owner") -> dict[str, str]:
    return {"Cookie": f"sb_agent_session={token}"}


# ---------------------------------------------------------------------------
# 1. Phase A (V01)：能力接口、版本指纹、开关回退与治理看板单一来源
# ---------------------------------------------------------------------------

def test_phase_a_runtime_capabilities_and_governance_single_source(tmp_path: Path):
    flags_on = CollaborationFeatureFlags(
        team_collaboration=True,
        task_planning=True,
        auto_routing=True,
        parallel_readonly=True,
        parallel_mode_default="sequential_team",
    )
    env_on = _create_isolated_app(tmp_path / "on", flags=flags_on)
    resp = env_on.client.get("/runtime/capabilities", headers=_headers("tok-member"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["protocol_version"] == "2.0"
    assert body["status"] == "collaboration_ready"
    assert body["features"]["team_collaboration"] is True
    assert body["features"]["task_planning"] is True
    assert body["features"]["agent_profiles_manage"] is False  # 普通用户不可管理
    assert "team" in body["allowed_execution_preferences"]
    assert body["backend_build"]["build_id"]
    assert body["backend_build"]["started_at"]
    assert body["backend_build"]["agno_version"] == "3.3.6"
    # 安全约束：不暴露宿主机路径或 PID
    raw_str = json.dumps(body, ensure_ascii=False)
    assert "/Users/" not in raw_str
    assert "pid" not in raw_str.lower()

    # 治理看板 parallel_mode_default 与能力接口共享单一配置源
    gov_resp = env_on.client.get("/governance/dashboard", headers=_headers("tok-member"))
    assert gov_resp.status_code == 200
    assert gov_resp.json()["parallel_mode_default"] == body["parallel_mode_default"] == "sequential_team"

    # 关闭协作开关后自动安全回退
    flags_off = CollaborationFeatureFlags(team_collaboration=False, task_planning=False, parallel_readonly=False)
    env_off = _create_isolated_app(tmp_path / "off", flags=flags_off)
    off_body = env_off.client.get("/runtime/capabilities", headers=_headers("tok-owner")).json()
    assert off_body["status"] == "single_agent_only"
    assert off_body["features"]["team_collaboration"] is False
    assert "team" not in off_body["allowed_execution_preferences"]
    assert off_body["disabled_reasons"]["team_collaboration"]


# ---------------------------------------------------------------------------
# 2. Phase B (§2.2 反例验证)：同步钩子丢协程 vs 异步钩子真实命中
# ---------------------------------------------------------------------------

def test_phase_b_section_2_2_sync_hook_pitfall_vs_async_hook_fix():
    hits: list[str] = []

    @tool
    def lookup(doc: str) -> str:
        """读取文档"""
        hits.append(doc)
        return f"OK:{doc}"

    def broken_sync_hook(function_name, function_call, arguments):
        # 2.2 节反例：在异步路径中直接返回未 await 的协程
        return function_call(**arguments)

    async def fixed_async_hook(function_name, function_call, arguments):
        res = function_call(**arguments)
        if asyncio.iscoroutine(res):
            res = await res
        return res

    def _run_with(hook):
        hits.clear()
        m1 = Agent(
            id="reader-a",
            name="核对员A",
            model=ScriptedTeamModel(
                "m1",
                lambda idx, msgs, tools: (
                    {"tool_calls": [{"id": "c1", "name": "lookup", "arguments": {"doc": "contract"}}]}
                    if idx == 0
                    else {"content": "found contract"}
                ),
            ),
            tools=[lookup],
            tool_hooks=[hook],
        )
        team = Team(
            mode=TeamMode.coordinate,
            members=[m1],
            model=ScriptedTeamModel(
                "lead",
                lambda idx, msgs, tools: (
                    {"tool_calls": [{"id": "d1", "name": "delegate_task_to_member", "arguments": {"member_id": "reader-a", "task": "read"}}]}
                    if idx == 0
                    else {"content": "summary"}
                ),
            ),
            tool_hooks=[hook],
            store_member_responses=True,
            stream_member_events=True,
        )

        async def _go():
            out = None
            async for ev in team.arun("go", stream=True, stream_events=True, yield_run_output=True):
                if hasattr(ev, "member_responses"):
                    out = ev
            return out

        return asyncio.run(_go()), list(hits)

    # 同步钩子对比：2.7.3 存在未 await 协程丢调用的坑，3.3.6 已修复为可正常执行；
    # 业务侧仍统一使用异步安全钩子以支持异步取消/并发控制与跨版本兼容。
    _, sync_hits = _run_with(broken_sync_hook)
    assert sync_hits == ["contract"]

    # 正确异步钩子：工具真实命中且返回有效 member_responses
    out, good_hits = _run_with(fixed_async_hook)
    assert good_hits == ["contract"]
    assert len(out.member_responses or []) == 1
    assert out.member_responses[0].parent_run_id == out.run_id


# ---------------------------------------------------------------------------
# 3. Phase B (§1.1 + V02)：两份多页 PDF 3 组对照用例、/ask vs /ask/stream、幂等与 S6 拦截
# ---------------------------------------------------------------------------

def _make_doc_compare_model_factory(contract_id: str, minutes_id: str, captured_models: dict[str, ScriptedTeamModel] | None = None):
    """构造真实读写 PDF 的离线脚本模型：完全基于工具真实返回计算差异，绝不写死答案。"""

    def _extract_file_version(msgs: list[dict[str, Any]]) -> str:
        for m in reversed(msgs):
            if m["role"] == "tool" and "file_version" in m["content"]:
                try:
                    data = json.loads(m["content"])
                    if data.get("file_version"):
                        return str(data["file_version"])
                except Exception:
                    pass
        return "unknown"

    def _extract_read_result(msgs: list[dict[str, Any]]) -> dict[str, Any]:
        for m in reversed(msgs):
            if m["role"] == "tool" and "evidence_id" in m["content"]:
                try:
                    return json.loads(m["content"])
                except Exception:
                    pass
        return {}

    def _member_handler(file_id: str, target_page: int, label: str):
        def _h(idx: int, msgs: list[dict[str, Any]], tools: list[str]) -> dict[str, Any]:
            if idx == 0:
                return {"tool_calls": [{"id": f"out-{label}", "name": "attachment_outline", "arguments": {"file_id": file_id}}]}
            if idx == 1:
                ver = _extract_file_version(msgs)
                return {
                    "tool_calls": [
                        {
                            "id": f"read-{label}",
                            "name": "attachment_read",
                            "arguments": {"file_id": file_id, "file_version": ver, "start": target_page, "end": target_page},
                        }
                    ]
                }
            res = _extract_read_result(msgs)
            ev_id = res.get("evidence_id", "")
            page_text = ""
            for p in res.get("pages") or []:
                page_text += str(p.get("text") or "")
            # 解析真实读到的文本（日期与金额）
            import re

            m_day = re.search(r"June\s+(\d+)", page_text)
            m_amt = re.search(r"(\d+)\s*WAN", page_text)
            day = int(m_day.group(1)) if m_day else None
            amt = int(m_amt.group(1)) if m_amt else None
            findings = []
            missing = []
            if day is not None:
                findings.append({"item": "交付日", "value": f"6月{day}日", "locator": f"第 {target_page} 页", "evidence_ref": ev_id})
            else:
                missing.append(f"{label}未提供交付日期")
            if amt is not None:
                findings.append({"item": "含税金额", "value": f"{amt}万元", "locator": f"第 {target_page} 页", "evidence_ref": ev_id})
            else:
                missing.append(f"{label}未提供金额")
            return {
                "content": json.dumps(
                    {"findings": findings, "evidence_refs": [ev_id] if ev_id else [], "missing": missing, "status": "ok"},
                    ensure_ascii=False,
                )
            }

        return _h

    def _coord_handler(idx: int, msgs: list[dict[str, Any]], tools: list[str]) -> dict[str, Any]:
        if idx == 0:
            return {
                "tool_calls": [
                    {"id": "del-1", "name": "delegate_task_to_member", "arguments": {"member_id": "contract-reader", "task": "核对合同交付日期与金额"}}
                ]
            }
        if idx == 1:
            return {
                "tool_calls": [
                    {"id": "del-2", "name": "delegate_task_to_member", "arguments": {"member_id": "minutes-reader", "task": "核对验收纪要交付日期与金额"}}
                ]
            }
        # 从两个成员真实返回汇总差异
        tool_outputs = [m["content"] for m in msgs if m["role"] == "tool"]
        parsed = []
        for raw in tool_outputs:
            try:
                start = raw.find("{")
                end = raw.rfind("}")
                parsed.append(json.loads(raw[start : end + 1]))
            except Exception:
                parsed.append({})
        c_data = parsed[0] if len(parsed) > 0 else {}
        m_data = parsed[1] if len(parsed) > 1 else {}

        def _get_num(data: dict[str, Any], item_name: str) -> int | None:
            import re

            for f in data.get("findings") or []:
                if f.get("item") == item_name:
                    m = re.search(r"(\d+)", str(f.get("value") or "").replace("6月", ""))
                    if m:
                        return int(m.group(1))
            return None

        c_day, m_day = _get_num(c_data, "交付日"), _get_num(m_data, "交付日")
        c_amt, m_amt = _get_num(c_data, "含税金额"), _get_num(m_data, "含税金额")
        c_ev = (c_data.get("evidence_refs") or [""])[0]
        m_ev = (m_data.get("evidence_refs") or [""])[0]

        lines = ["### 核对结论（双方证据并列，不直接认定哪份生效）"]
        if c_day is not None and m_day is not None:
            diff_d = m_day - c_day
            lines.append(
                f"- **交付日期**：合同为 6 月 {c_day} 日（{c_ev}），验收纪要为 6 月 {m_day} 日（{m_ev}），纪要比合同晚 {diff_d} 天。"
            )
        if c_amt is not None and m_amt is not None:
            if c_amt == m_amt:
                lines.append(f"- **含税金额**：合同与验收纪要金额一致，均为 {c_amt} 万元（{c_ev}、{m_ev}）。")
            else:
                lines.append(
                    f"- **含税金额**：合同为 {c_amt} 万元（{c_ev}），验收纪要为 {m_amt} 万元（{m_ev}），纪要少 {c_amt - m_amt} 万元。"
                )
        elif c_amt is not None and m_amt is None:
            lines.append(f"- **含税金额**：合同为 {c_amt} 万元（{c_ev}）；**纪要未提供金额**（{m_ev}），需单独确认。")
        return {"content": "\n".join(lines)}

    def _factory(role_or_id: str, model_ref: str) -> ScriptedTeamModel:
        if role_or_id == "coordinator":
            m = ScriptedTeamModel("coord", _coord_handler)
        elif role_or_id == "contract-reader":
            m = ScriptedTeamModel("contract", _member_handler(contract_id, 2, "合同"))
        else:
            m = ScriptedTeamModel("minutes", _member_handler(minutes_id, 3, "纪要"))
        if captured_models is not None:
            captured_models[role_or_id] = m
        return m

    return _factory


def test_phase_b_two_pdfs_three_variants_ask_and_stream_and_dedupe(tmp_path: Path):
    env = _create_isolated_app(tmp_path)

    # 上传三组 PDF 变体（第 1 组：6/15 120万 vs 6/20 118万；第 2 组：纪要改 6/18 120万；第 3 组：纪要删金额）
    pdf_contract = _build_multipage_pdf(["Cover Page Distractor", "Delivery June 15, Tax Amount 120 WAN", "Appendix"])
    pdf_minutes_v1 = _build_multipage_pdf(["Meeting Title", "Attendees Only", "Delivery June 20, Tax Amount 118 WAN"])
    pdf_minutes_v2 = _build_multipage_pdf(["Meeting Title", "Attendees Only", "Delivery June 18, Tax Amount 120 WAN"])
    pdf_minutes_v3 = _build_multipage_pdf(["Meeting Title", "Attendees Only", "Delivery June 20, No amount clause"])

    att_c = env.att_service.save(filename="合同.pdf", content_type="application/pdf", content=pdf_contract, user_id="owner-1", session_id="s-b1")
    att_m1 = env.att_service.save(filename="验收纪要.pdf", content_type="application/pdf", content=pdf_minutes_v1, user_id="owner-1", session_id="s-b1")
    att_m2 = env.att_service.save(filename="验收纪要.pdf", content_type="application/pdf", content=pdf_minutes_v2, user_id="owner-1", session_id="s-b2")
    att_c2 = env.att_service.save(filename="合同.pdf", content_type="application/pdf", content=pdf_contract, user_id="owner-1", session_id="s-b2")
    att_m3 = env.att_service.save(filename="验收纪要.pdf", content_type="application/pdf", content=pdf_minutes_v3, user_id="owner-1", session_id="s-b3")
    att_c3 = env.att_service.save(filename="合同.pdf", content_type="application/pdf", content=pdf_contract, user_id="owner-1", session_id="s-b3")

    query = "分别核对合同和验收纪要，列出交付日期与金额的差异。每条结论标明文件和页码，不确定的地方单独列出。"

    # 变体 1：通过 POST /ask 运行
    captured: dict[str, ScriptedTeamModel] = {}
    env.team_runner.model_factory = _make_doc_compare_model_factory(att_c.id, att_m1.id, captured)
    r1 = env.client.post(
        "/ask",
        headers=_headers(),
        json={
            "query": query,
            "session_id": "s-b1",
            "attachment_ids": [att_c.id, att_m1.id],
            "client_request_id": "req-b-001",
            "execution_preference": "team",
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["status"] == "success"
    assert d1["execution_source"] == "team_coordinate"
    assert "晚 5 天" in d1["response_text"]
    assert "少 2 万元" in d1["response_text"]
    assert "ev-01" in d1["response_text"] and "ev-02" in d1["response_text"]
    assert d1["s6_report"]["passed"] is True
    assert len(d1["task"]["member_runs"]) == 2
    # S4/S2 隔离校验：每个成员仅持有受控只读工具，且合同员看不到纪要的 file_id
    assert set(captured["contract-reader"].captured_tool_names[0]) == {"attachment_outline", "attachment_read"}
    assert set(captured["minutes-reader"].captured_tool_names[0]) == {"attachment_outline", "attachment_read"}
    assert att_m1.id not in json.dumps(captured["contract-reader"].captured_messages[0])
    assert att_c.id not in json.dumps(captured["minutes-reader"].captured_messages[0])

    # 刷新后可通过 GET /tasks/{id} 和 GET /tasks/{id}/members/{member_run_id} 核对相同成员与原文依据
    task_id = d1["task_id"]
    m_run_id = d1["task"]["member_runs"][0]["member_run_id"]
    m_detail = env.client.get(f"/tasks/{task_id}/members/{m_run_id}", headers=_headers()).json()["member"]
    assert len(m_detail["evidences"]) == 1
    assert "120 WAN" in m_detail["evidences"][0]["snippet"]
    # 跨账号不可访问（404）
    assert env.client.get(f"/tasks/{task_id}/members/{m_run_id}", headers=_headers("tok-member")).status_code == 404

    # 幂等去重：同 client_request_id + 同内容不重复运行
    r1_dup = env.client.post(
        "/ask",
        headers=_headers(),
        json={
            "query": query,
            "session_id": "s-b1",
            "attachment_ids": [att_c.id, att_m1.id],
            "client_request_id": "req-b-001",
            "execution_preference": "team",
        },
    )
    assert r1_dup.status_code == 200
    assert r1_dup.json()["deduped"] is True
    assert r1_dup.json()["task_id"] == task_id

    # 同 client_request_id 换内容 -> 409 冲突
    r1_conflict = env.client.post(
        "/ask",
        headers=_headers(),
        json={
            "query": "改了完全不同的核对目标",
            "session_id": "s-b1",
            "attachment_ids": [att_c.id, att_m1.id],
            "client_request_id": "req-b-001",
            "execution_preference": "team",
        },
    )
    assert r1_conflict.status_code == 409

    # 变体 1 通过 POST /ask/stream 独立验收：结论一致且输出完整 NDJSON 2.0 trace_updated
    env.team_runner.model_factory = _make_doc_compare_model_factory(att_c.id, att_m1.id)
    rs = env.client.post(
        "/ask/stream",
        headers=_headers(),
        json={
            "query": query,
            "session_id": "s-b1",
            "attachment_ids": [att_c.id, att_m1.id],
            "client_request_id": "req-b-stream-001",
            "execution_preference": "team",
        },
    )
    assert rs.status_code == 200
    stream_events = [json.loads(line) for line in rs.text.strip().splitlines() if line.strip()]
    stages = [e["payload"]["trace"]["stage"] for e in stream_events if e["type"] == "trace_updated"]
    assert "team_started" in stages
    assert "member_tool" in stages
    assert "member_result" in stages
    assert "verification" in stages
    terminal = [e for e in stream_events if e["type"] == "run_completed"]
    assert len(terminal) == 1
    assert "晚 5 天" in terminal[0]["payload"]["result"]["response_text"]
    assert "少 2 万元" in terminal[0]["payload"]["result"]["response_text"]
    # 序号严格单调递增
    seqs = [e["sequence"] for e in stream_events]
    assert seqs == list(range(1, len(seqs) + 1))

    # 变体 2：纪要改为 6 月 18 日、120 万元 -> 必须变为晚 3 天、金额一致
    env.team_runner.model_factory = _make_doc_compare_model_factory(att_c2.id, att_m2.id)
    r2 = env.client.post(
        "/ask",
        headers=_headers(),
        json={"query": query, "session_id": "s-b2", "attachment_ids": [att_c2.id, att_m2.id], "execution_preference": "team"},
    )
    assert r2.status_code == 200
    assert "晚 3 天" in r2.json()["response_text"]
    assert "金额一致" in r2.json()["response_text"]

    # 变体 3：删除纪要金额 -> 必须报告“纪要未提供金额”
    env.team_runner.model_factory = _make_doc_compare_model_factory(att_c3.id, att_m3.id)
    r3 = env.client.post(
        "/ask",
        headers=_headers(),
        json={"query": query, "session_id": "s-b3", "attachment_ids": [att_c3.id, att_m3.id], "execution_preference": "team"},
    )
    assert r3.status_code == 200
    assert "纪要未提供金额" in r3.json()["response_text"]


def test_phase_b_negative_guards_cross_file_revoked_zero_hits_fabricated_citation(tmp_path: Path):
    env = _create_isolated_app(tmp_path)
    pdf_a = _build_multipage_pdf(["P1", "Delivery June 15, Tax Amount 120 WAN"])
    pdf_b = _build_multipage_pdf(["P1", "P2", "Delivery June 20, Tax Amount 118 WAN"])
    att_a = env.att_service.save(filename="合同.pdf", content_type="application/pdf", content=pdf_a, user_id="owner-1", session_id="s-neg")
    att_b = env.att_service.save(filename="验收纪要.pdf", content_type="application/pdf", content=pdf_b, user_id="owner-1", session_id="s-neg")
    query = "分别核对合同和验收纪要差异"

    # 反例 1：协调模型不委派直接声称“已完成” -> S6 必须拦截并标 failed
    env.team_runner.model_factory = lambda role, mref: ScriptedTeamModel(role, lambda idx, m, t: {"content": "已完成核对，无差异。"})
    r_zero = env.client.post(
        "/ask",
        headers=_headers(),
        json={"query": query, "session_id": "s-neg", "attachment_ids": [att_a.id, att_b.id], "execution_preference": "team"},
    )
    assert r_zero.json()["status"] == "error"
    assert r_zero.json()["s6_report"]["passed"] is False
    assert r_zero.json()["task"]["status"] == "failed"

    # 反例 2：合同核对员越权尝试读取纪要文件 att_b.id -> 工具拒绝，S6 拦截
    def _cross_file_factory(role, mref):
        if role == "coordinator":
            return ScriptedTeamModel(
                role,
                lambda idx, m, t: (
                    {"tool_calls": [{"id": "d1", "name": "delegate_task_to_member", "arguments": {"member_id": "contract-reader", "task": "read"}}]}
                    if idx == 0
                    else {"content": "尝试汇总"}
                ),
            )
        return ScriptedTeamModel(
            role,
            lambda idx, m, t: (
                {"tool_calls": [{"id": "bad", "name": "attachment_outline", "arguments": {"file_id": att_b.id}}]}
                if idx == 0
                else {"content": '{"findings":[],"evidence_refs":[],"missing":["denied"],"status":"failed"}'}
            ),
        )

    env.team_runner.model_factory = _cross_file_factory
    r_cross = env.client.post(
        "/ask",
        headers=_headers(),
        json={"query": query, "session_id": "s-neg", "attachment_ids": [att_a.id, att_b.id], "execution_preference": "team"},
    )
    assert r_cross.json()["status"] == "error"
    assert r_cross.json()["s6_report"]["passed"] is False

    # 反例 3：主智能体在最终答复中伪造未签发的证据编号 ev-99 -> S6 必须拦截
    base_factory = _make_doc_compare_model_factory(att_a.id, att_b.id)

    def _fabricated_factory(role, mref):
        m = base_factory(role, mref)
        if role == "coordinator":
            orig = m._handler

            def _wrapped(idx, msgs, tools):
                res = orig(idx, msgs, tools)
                if "content" in res:
                    res["content"] += "（另见伪造依据 ev-99）"
                return res

            m._handler = _wrapped
        return m

    env.team_runner.model_factory = _fabricated_factory
    r_fab = env.client.post(
        "/ask",
        headers=_headers(),
        json={"query": query, "session_id": "s-neg", "attachment_ids": [att_a.id, att_b.id], "execution_preference": "team"},
    )
    assert r_fab.json()["status"] == "error"
    assert any("ev-99" in d for d in r_fab.json()["s6_report"]["defects"])


# ---------------------------------------------------------------------------
# 4. Phase C (V03 + V06)：统一路由、三类通用规划任务、DAG 护栏与计划修订
# ---------------------------------------------------------------------------

def test_phase_c_unified_routing_and_three_dynamic_scenarios(tmp_path: Path):
    att_service = AttachmentService(root=tmp_path / "att")
    pdf1 = att_service.save(filename="报价单A.pdf", content_type="application/pdf", content=_build_multipage_pdf(["Price 100"]), user_id="u1", session_id="s1")
    pdf2 = att_service.save(filename="报价单B.pdf", content_type="application/pdf", content=_build_multipage_pdf(["Price 120"]), user_id="u1", session_id="s1")
    pdf3 = att_service.save(filename="更正公告.pdf", content_type="application/pdf", content=_build_multipage_pdf(["Effective 2026-12-20 Price 115"]), user_id="u1", session_id="s1")
    csv_orders = att_service.save(filename="订单表.csv", content_type="text/csv", content=b"order_id,amount\nO1,100\nO2,80\n", user_id="u1", session_id="s1")
    csv_refunds = att_service.save(filename="退款表.csv", content_type="text/csv", content=b"order_id,refund\nO1,20\nO3,10\n", user_id="u1", session_id="s1")

    # 简单问候 & 平台能力咨询 -> 单智能体，0 规划调用
    d_greet = classify_chat_request(query="你好", attachments=[])
    assert d_greet.route == "single" and d_greet.planning_model_calls == 0
    d_meta = classify_chat_request(query="你能用多智能体吗", attachments=[])
    assert d_meta.route == "single" and d_meta.planning_model_calls == 0

    # 无附件但明确复杂多视角评估 -> 自动路由至通用多角色协作（research + review）
    d_multi_angle = classify_chat_request(
        query="帮我从架构、成本和安全三个视角评估一下要不要拆微服务，列出权衡与风险",
        attachments=[],
    )
    assert d_multi_angle.route == "team" and d_multi_angle.scenario == "general_research_review"

    # 仅解释术语 / 只解释配置 -> 单智能体
    d_explain = classify_chat_request(query="解释一下含税金额术语", attachments=[pdf1, pdf2])
    assert d_explain.route == "single"
    d_cfg = classify_chat_request(query="只解释配置样例的字段含义", attachments=[])
    assert d_cfg.route == "single"

    # 用户强制 single 禁止自动拉起团队
    d_force_single = classify_chat_request(query="核对三份项目材料找矛盾", attachments=[pdf1, pdf2, pdf3], execution_preference="single")
    assert d_force_single.route == "single"

    # 两期月报 -> 固定 4 步 Workflow
    d_monthly = classify_chat_request(query="对比两期月报差额并输出 Excel", attachments=[])
    assert d_monthly.route == "workflow"

    # 仅列工作表名绝不误判为月报
    d_sheets = classify_chat_request(query="只列这两份月报的工作表名称，不计算差额", attachments=[])
    assert d_sheets.route != "workflow"

    # 3 份项目材料矛盾 -> TeamMode.tasks
    d_3doc = classify_chat_request(query="核对三份项目材料找矛盾，根据更正公告生效日期区分现行价格", attachments=[pdf1, pdf2, pdf3])
    assert d_3doc.route == "team" and d_3doc.team_mode == "tasks" and d_3doc.scenario == "multi_doc_contradiction"

    # 订单 + 退款异常关联 -> TeamMode.tasks data_anomaly（绝不转月报相减）
    d_data = classify_chat_request(query="分别提取订单表和退款表，按订单号关联计算已匹配净额并查异常", attachments=[csv_orders, csv_refunds])
    assert d_data.route == "team" and d_data.scenario == "data_anomaly"

    # 授权代码目录审阅 -> TeamMode.tasks code_review
    code_dir = tmp_path / "sample_repo"
    code_dir.mkdir()
    (code_dir / "api_schema.py").write_text("FIELD_NAME = 'customer_id'\n", encoding="utf-8")
    (code_dir / "client_call.py").write_text("payload = {'cust_id': 123}\n", encoding="utf-8")
    d_code = classify_chat_request(query="审阅代码目录接口定义与调用端字段名不一致并标出行号", attachments=[], code_directory=code_dir)
    assert d_code.route == "team" and d_code.scenario == "code_review"

    # 缺少附件 -> needs_input
    d_missing = classify_chat_request(query="分别核对合同和纪要差异", attachments=[pdf1], execution_preference="team")
    assert d_missing.route == "needs_input" and d_missing.missing_info


def test_phase_c_code_directory_review_and_plan_amendment(tmp_path: Path):
    code_dir = tmp_path / "repo"
    code_dir.mkdir()
    (code_dir / "schema.py").write_text("class Order:\n    customer_id: str\n", encoding="utf-8")
    (code_dir / "caller.py").write_text("def send():\n    return {'cust_id': 'u1'}\n", encoding="utf-8")

    task_store = TaskStore(root=tmp_path / "tasks")
    att_service = AttachmentService(root=tmp_path / "att")
    profile_store = AgentProfileStore(root=tmp_path / "profiles")

    def _code_factory(role_or_id: str, model_ref: str):
        if role_or_id == "coordinator":
            def _h(idx, msgs, tools):
                if idx == 0:
                    return {"tool_calls": [{"id": "d1", "name": "delegate_task_to_member", "arguments": {"member_id": "code-reviewer-1", "task": "check caller"}}]}
                if idx == 1:
                    return {"tool_calls": [{"id": "d2", "name": "delegate_task_to_member", "arguments": {"member_id": "code-reviewer-2", "task": "check schema"}}]}
                return {"content": "发现字段不一致：schema.py L2 为 customer_id，caller.py L2 为 cust_id（依据 ev-01、ev-02）。"}
            return ScriptedTeamModel("coord", _h)
        target = "caller.py" if role_or_id == "code-reviewer-1" else "schema.py"

        def _mh(idx, msgs, tools):
            if idx == 0:
                return {"tool_calls": [{"id": "l1", "name": "code_list", "arguments": {}}]}
            if idx == 1:
                return {"tool_calls": [{"id": "r1", "name": "code_read", "arguments": {"rel_path": target, "start_line": 1, "end_line": 10}}]}
            ev_id = "ev-01"
            for m in reversed(msgs):
                if m["role"] == "tool" and "evidence_id" in m["content"]:
                    ev_id = json.loads(m["content"])["evidence_id"]
                    break
            return {"content": json.dumps({"findings": [{"file": target, "line": 2, "evidence_ref": ev_id}], "evidence_refs": [ev_id], "missing": [], "status": "ok"})}

        return ScriptedTeamModel(role_or_id, _mh)

    runner = TeamCollaborationRunner(
        task_store=task_store,
        attachment_service=att_service,
        profile_store=profile_store,
        model_factory=_code_factory,
    )
    task, _ = task_store.create_or_dedupe_task(user_id="u1", session_id="s-code", original_goal="审阅代码目录字段一致性")
    res = runner.run_task(
        task=task,
        user_id="u1",
        session_id="s-code",
        run_id="run-code-1",
        attachments=[],
        team_mode="coordinate",
        scenario="code_review",
        code_directory=code_dir,
    )
    assert res.status == "success"
    assert "customer_id" in res.response_text and "cust_id" in res.response_text
    assert len(res.evidence_catalog) == 2

    # 计划修订：submit_instruction(amend) 递增 plan_version
    task2, _ = task_store.create_or_dedupe_task(user_id="u1", session_id="s-code", original_goal="三份材料矛盾排查", steps=res.task.steps)
    amended, _ = task_store.submit_instruction(
        task2.task_id,
        user_id="u1",
        client_request_id="amend-1",
        kind="amend",
        content="只看华东区口径",
        invalidated_step_ids=["synthesize"],
    )
    assert amended.plan_version == 2
    assert any(s.step_id == "synthesize" and s.status == "invalidated" for s in amended.steps)


# ---------------------------------------------------------------------------
# 5. Phase D (V04 + V05 + V06)：真实并发重叠、批次上限=2、单分支重试与单成员取消
# ---------------------------------------------------------------------------

def test_phase_d_real_parallel_overlap_and_batch_limit_two(tmp_path: Path):
    """使用 threading.Barrier(2) 强制证明两个只读工具真实时间区间重叠，且 3 任务超批被拦截。"""
    barrier = threading.Barrier(2, timeout=5.0)

    def _barrier_observer(member_id: str, tool_name: str) -> None:
        if tool_name == "attachment_read" and member_id in {"doc-reader-1", "doc-reader-2"}:
            barrier.wait()

    env = _create_isolated_app(
        tmp_path,
        flags=CollaborationFeatureFlags(team_collaboration=True, task_planning=True, parallel_readonly=True, max_parallel_readonly_members=2),
        tool_observer=_barrier_observer,
    )
    a1 = env.att_service.save(filename="材料1.pdf", content_type="application/pdf", content=_build_multipage_pdf(["Item1 Price 100"]), user_id="owner-1", session_id="s-par")
    a2 = env.att_service.save(filename="材料2.pdf", content_type="application/pdf", content=_build_multipage_pdf(["Item2 Price 120"]), user_id="owner-1", session_id="s-par")
    a3 = env.att_service.save(filename="更正公告.pdf", content_type="application/pdf", content=_build_multipage_pdf(["Notice Effective Price 115"]), user_id="owner-1", session_id="s-par")

    batch3_rejected = {"seen": False}
    created_task_ids: list[str] = []

    def _parallel_factory(role_or_id: str, model_ref: str):
        if role_or_id == "coordinator":
            def _ch(idx, msgs, tools):
                import re

                # 从真实 Agno create_task 工具输出提取框架分配的 task_id
                for m in msgs:
                    if m["role"] == "tool":
                        if "单批并行任务数上限为 2" in m["content"]:
                            batch3_rejected["seen"] = True
                        for found_id in re.findall(r"Task created:\s*\[([A-Za-z0-9_-]+)\]", m["content"]):
                            if found_id not in created_task_ids:
                                created_task_ids.append(found_id)
                if idx == 0:
                    return {
                        "tool_calls": [
                            {"id": "ct1", "name": "create_task", "arguments": {"title": "读材料1", "description": "read 1", "assignee": "doc-reader-1"}},
                            {"id": "ct2", "name": "create_task", "arguments": {"title": "读材料2", "description": "read 2", "assignee": "doc-reader-2"}},
                            {"id": "ct3", "name": "create_task", "arguments": {"title": "读更正公告", "description": "read 3", "assignee": "notice-reader-3"}},
                        ]
                    }
                if idx == 1:
                    # 故意一次尝试并行 3 个任务 -> 必须被钩子拒绝，不能静默丢掉第 3 个！
                    return {"tool_calls": [{"id": "par3", "name": "execute_tasks_parallel", "arguments": {"task_ids": list(created_task_ids)}}]}
                if idx == 2:
                    # 拆批：先并行前 2 个（触发 Barrier(2) 证明真实并发重叠！）
                    return {"tool_calls": [{"id": "par2", "name": "execute_tasks_parallel", "arguments": {"task_ids": created_task_ids[:2]}}]}
                if idx == 3:
                    # 再执行第 3 个（无漏跑）
                    return {"tool_calls": [{"id": "ex3", "name": "execute_task", "arguments": {"task_id": created_task_ids[2], "member_id": "notice-reader-3"}}]}
                if idx == 4:
                    return {"tool_calls": [{"id": "done", "name": "mark_all_complete", "arguments": {"summary": "三份材料已核对完毕"}}]}
                return {"content": "三份材料核对完成：更正公告生效价 115（ev-01、ev-02、ev-03）。"}

            return ScriptedTeamModel("coord-par", _ch)

        fid_map = {"doc-reader-1": a1.id, "doc-reader-2": a2.id, "notice-reader-3": a3.id}
        fid = fid_map[role_or_id]

        def _mh(idx, msgs, tools):
            if idx == 0:
                return {"tool_calls": [{"id": f"o-{role_or_id}", "name": "attachment_outline", "arguments": {"file_id": fid}}]}
            if idx == 1:
                ver = json.loads([m["content"] for m in msgs if m["role"] == "tool"][-1])["file_version"]
                return {"tool_calls": [{"id": f"r-{role_or_id}", "name": "attachment_read", "arguments": {"file_id": fid, "file_version": ver, "start": 1, "end": 1}}]}
            ev_id = json.loads([m["content"] for m in msgs if m["role"] == "tool"][-1])["evidence_id"]
            return {"content": json.dumps({"findings": [{"source": role_or_id, "evidence_ref": ev_id}], "evidence_refs": [ev_id], "missing": [], "status": "ok"})}

        return ScriptedTeamModel(role_or_id, _mh)

    env.team_runner.model_factory = _parallel_factory
    task, _ = env.task_store.create_or_dedupe_task(user_id="owner-1", session_id="s-par", original_goal="三份材料找矛盾")
    res = env.team_runner.run_task(
        task=task,
        user_id="owner-1",
        session_id="s-par",
        run_id="run-par-1",
        attachments=[a1, a2, a3],
        team_mode="tasks",
        scenario="multi_doc_contradiction",
        use_parallel=True,
    )
    assert res.status == "success"
    assert batch3_rejected["seen"] is True  # 超批 3 个任务确实被拦截并拆批
    assert res.concurrency_telemetry["peak_in_flight"] == 2  # 并发峰值恰为 2
    # 验证两个 attachment_read 真实时间区间重叠
    reads = [t for t in res.concurrency_telemetry["tool_timings"] if t["tool_name"] == "attachment_read" and t["member_instance_id"] in {"doc-reader-1", "doc-reader-2"}]
    assert len(reads) == 2
    assert max(reads[0]["started_mono"], reads[1]["started_mono"]) < min(reads[0]["finished_mono"], reads[1]["finished_mono"])
    assert len(res.evidence_catalog) == 3  # 第 3 个任务未丢弃


def test_phase_d_single_branch_retry_preserves_succeeded_branch_and_member_cancel_blocks_stale_write(tmp_path: Path):
    env = _create_isolated_app(tmp_path)
    att_a = env.att_service.save(filename="合同.pdf", content_type="application/pdf", content=_build_multipage_pdf(["P1", "Delivery June 15, Tax Amount 120 WAN"]), user_id="owner-1", session_id="s-retry")
    att_b = env.att_service.save(filename="验收纪要.pdf", content_type="application/pdf", content=_build_multipage_pdf(["P1", "P2", "Delivery June 20, Tax Amount 118 WAN"]), user_id="owner-1", session_id="s-retry")

    call_counts = {"contract-reader": 0, "minutes-reader": 0}
    minutes_attempts = {"n": 0}

    def _retry_factory(role_or_id: str, model_ref: str):
        if role_or_id == "coordinator":
            def _ch(idx, msgs, tools):
                # 首次 pass 委派两个成员；自动重试 pass 只委派失败的 minutes-reader
                sys_text = "\n".join(m["content"] for m in msgs if m["role"] == "system")
                is_retry_pass = "已验收复用" in sys_text
                if is_retry_pass:
                    if idx == 0:
                        return {"tool_calls": [{"id": "dr", "name": "delegate_task_to_member", "arguments": {"member_id": "minutes-reader", "task": "retry minutes"}}]}
                    return {"content": "单分支重试后汇总完成（ev-01、ev-02）。"}
                if idx == 0:
                    return {"tool_calls": [{"id": "d1", "name": "delegate_task_to_member", "arguments": {"member_id": "contract-reader", "task": "read contract"}}]}
                if idx == 1:
                    return {"tool_calls": [{"id": "d2", "name": "delegate_task_to_member", "arguments": {"member_id": "minutes-reader", "task": "read minutes"}}]}
                return {"content": "首次汇总"}

            return ScriptedTeamModel("coord-retry", _ch)

        if role_or_id == "contract-reader":
            def _ah(idx, msgs, tools):
                if idx == 0:
                    call_counts["contract-reader"] += 1
                    return {"tool_calls": [{"id": "oa", "name": "attachment_outline", "arguments": {"file_id": att_a.id}}]}
                if idx == 1:
                    ver = json.loads([m["content"] for m in msgs if m["role"] == "tool"][-1])["file_version"]
                    return {"tool_calls": [{"id": "ra", "name": "attachment_read", "arguments": {"file_id": att_a.id, "file_version": ver, "start": 2, "end": 2}}]}
                ev = json.loads([m["content"] for m in msgs if m["role"] == "tool"][-1])["evidence_id"]
                return {"content": json.dumps({"findings": [{"item": "交付日", "value": "6月15日", "evidence_ref": ev}], "evidence_refs": [ev], "missing": [], "status": "ok"})}

            return ScriptedTeamModel("a", _ah)

        # minutes-reader：第 1 次尝试模拟瞬态失败（抛异常或返回空），第 2 次尝试成功
        minutes_attempts["n"] += 1
        cur_try = minutes_attempts["n"]

        def _bh(idx, msgs, tools):
            if cur_try == 1:
                call_counts["minutes-reader"] += 1
                raise TimeoutError("模拟 B 分支首次超时")
            if idx == 0:
                call_counts["minutes-reader"] += 1
                return {"tool_calls": [{"id": "ob", "name": "attachment_outline", "arguments": {"file_id": att_b.id}}]}
            if idx == 1:
                ver = json.loads([m["content"] for m in msgs if m["role"] == "tool"][-1])["file_version"]
                return {"tool_calls": [{"id": "rb", "name": "attachment_read", "arguments": {"file_id": att_b.id, "file_version": ver, "start": 3, "end": 3}}]}
            ev = json.loads([m["content"] for m in msgs if m["role"] == "tool"][-1])["evidence_id"]
            return {"content": json.dumps({"findings": [{"item": "交付日", "value": "6月20日", "evidence_ref": ev}], "evidence_refs": [ev], "missing": [], "status": "ok"})}

        return ScriptedTeamModel(f"b-{cur_try}", _bh)

    env.team_runner.model_factory = _retry_factory
    task, _ = env.task_store.create_or_dedupe_task(user_id="owner-1", session_id="s-retry", original_goal="核对合同与纪要")
    res = env.team_runner.run_task(
        task=task,
        user_id="owner-1",
        session_id="s-retry",
        run_id="run-retry-1",
        attachments=[att_a, att_b],
        team_mode="coordinate",
        scenario="doc_compare",
    )
    assert res.status == "success"
    assert call_counts["contract-reader"] == 1  # 已成功的 A 分支绝不重跑！
    assert call_counts["minutes-reader"] == 2  # 仅失败的 B 分支自动重试 1 次
    assert len(res.evidence_catalog) == 2

    # 单成员取消 + 阻断迟到写回（StaleWorkerError）
    from daily_agent.services.task_actions import TaskMemberRepository
    from daily_agent.task_models import TaskMemberAttempt, TaskStep

    t_cancel, _ = env.task_store.create_or_dedupe_task(
        user_id="owner-1",
        session_id="s-c",
        original_goal="测试单成员取消",
        steps=[
            TaskStep(step_id="s1", title="核对合同"),
            TaskStep(step_id="synthesize", title="汇总", depends_on=["s1"]),
        ],
    )
    _, lease = env.task_store.claim_task(t_cancel.task_id, user_id="owner-1", worker_id="w1")
    repo = TaskMemberRepository(env.task_store)
    m_att = TaskMemberAttempt(
        member_run_id="mrun-cancel-1",
        member_instance_id="contract-reader",
        step_id="s1",
        profile_id="document",
        role="document",
        display_name="合同核对员",
        state="running",
    )
    repo.upsert_member_attempt(t_cancel.task_id, user_id="owner-1", lease_token=lease, attempt=m_att)

    cancel_resp = env.client.post(f"/tasks/{t_cancel.task_id}/members/mrun-cancel-1/cancel", headers=_headers())
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["member"]["state"] == "cancelled"
    assert "synthesize" in cancel_resp.json()["affected_downstream_steps"]

    # 迟到的旧成员试图写回 -> 必须抛出 StaleWorkerError
    m_att.state = "completed"
    with pytest.raises(StaleWorkerError):
        repo.upsert_member_attempt(t_cancel.task_id, user_id="owner-1", lease_token=lease, attempt=m_att)


# ---------------------------------------------------------------------------
# 6. Phase E (V08)：智能体角色配置 CRUD、工具裁剪真实生效、停用即阻断与权限隔离
# ---------------------------------------------------------------------------

def test_phase_e_agent_profiles_crud_tool_restriction_and_disable_enforcement(tmp_path: Path):
    env = _create_isolated_app(tmp_path)

    # 管理员与普通成员查询差异
    r_admin = env.client.get("/agent-profiles", headers=_headers("tok-owner"))
    assert r_admin.status_code == 200
    assert r_admin.json()["can_manage"] is True
    assert r_admin.json()["total"] >= 6

    r_member = env.client.get("/agent-profiles", headers=_headers("tok-member"))
    assert r_member.status_code == 200
    assert r_member.json()["can_manage"] is False
    # 普通成员禁止修改（403）
    r_forbid = env.client.post("/agent-profiles", headers=_headers("tok-member"), json={"name": "非法创建", "role": "document"})
    assert r_forbid.status_code == 403

    # 管理员复制 data 角色并去掉 attachment_aggregate
    r_clone = env.client.post(
        "/agent-profiles",
        headers=_headers("tok-owner"),
        json={
            "name": "精简文档核对员",
            "role": "document",
            "clone_from": "data",
            "allowed_tools": ["attachment_outline"],
        },
    )
    assert r_clone.status_code == 200
    pid = r_clone.json()["profile"]["profile_id"]
    assert r_clone.json()["profile"]["allowed_tools"] == ["attachment_outline"]

    # 禁止写入密钥或越界工具（422）
    r_bad = env.client.patch(
        f"/agent-profiles/{pid}",
        headers=_headers("tok-owner"),
        json={"expected_revision": 1, "allowed_tools": ["shell"]},
    )
    assert r_bad.status_code == 422

    # 在真实 Team 运行中使用该受限 profile：模型请求可见工具严格只有 attachment_outline！
    att1 = env.att_service.save(filename="合同.pdf", content_type="application/pdf", content=_build_multipage_pdf(["P1", "Delivery June 15"]), user_id="owner-1", session_id="s-prof")
    att2 = env.att_service.save(filename="验收纪要.pdf", content_type="application/pdf", content=_build_multipage_pdf(["P1", "P2", "Delivery June 20"]), user_id="owner-1", session_id="s-prof")
    seen_tools_for_member: list[list[str]] = []

    def _prof_factory(role_or_id, model_ref):
        if role_or_id == "coordinator":
            return ScriptedTeamModel(
                "coord",
                lambda idx, m, t: (
                    {"tool_calls": [{"id": "d1", "name": "delegate_task_to_member", "arguments": {"member_id": "contract-reader", "task": "outline only"}}]}
                    if idx == 0
                    else {"content": "完成"}
                ),
            )

        def _mh(idx, m, tools):
            seen_tools_for_member.append(list(tools))
            return {"content": '{"findings":[],"evidence_refs":[],"missing":["no read tool"],"status":"ok"}'}

        return ScriptedTeamModel(role_or_id, _mh)

    env.team_runner.model_factory = _prof_factory
    env.client.post(
        "/ask",
        headers=_headers("tok-owner"),
        json={
            "query": "分别核对合同和验收纪要差异",
            "session_id": "s-prof",
            "attachment_ids": [att1.id, att2.id],
            "execution_preference": "team",
            "profile_id": pid,
        },
    )
    assert seen_tools_for_member and seen_tools_for_member[0] == ["attachment_outline"]

    # 更新配置 + 版本冲突 409 + 回滚 + 试运行
    r_upd = env.client.patch(
        f"/agent-profiles/{pid}",
        headers=_headers("tok-owner"),
        json={"expected_revision": 1, "enabled": False, "change_note": "临时停用"},
    )
    assert r_upd.status_code == 200 and r_upd.json()["profile"]["revision"] == 2

    # 过期 revision -> 409
    r_conflict = env.client.patch(
        f"/agent-profiles/{pid}",
        headers=_headers("tok-owner"),
        json={"expected_revision": 1, "name": "冲突名"},
    )
    assert r_conflict.status_code == 409

    # 停用后立即阻断新协作调用（403）
    r_blocked = env.client.post(
        "/ask",
        headers=_headers("tok-owner"),
        json={
            "query": "分别核对合同和验收纪要差异",
            "session_id": "s-prof",
            "attachment_ids": [att1.id, att2.id],
            "execution_preference": "team",
            "profile_id": pid,
        },
    )
    assert r_blocked.status_code == 403

    # 回滚至 v1 恢复启用，并做安全试运行
    r_rb = env.client.post(f"/agent-profiles/{pid}/rollback", headers=_headers("tok-owner"), json={"target_revision": 1})
    assert r_rb.status_code == 200 and r_rb.json()["profile"]["enabled"] is True and r_rb.json()["profile"]["revision"] == 3

    r_trial = env.client.post(
        f"/agent-profiles/{pid}/trial",
        headers=_headers("tok-owner"),
        json={"sample_goal": "检查边界", "requested_tools": ["attachment_outline", "attachment_aggregate"]},
    )
    assert r_trial.status_code == 200
    assert r_trial.json()["effective_tools"] == ["attachment_outline"]
    assert r_trial.json()["denied_tools"] == ["attachment_aggregate"]
    assert r_trial.json()["write_access"] is False


# ---------------------------------------------------------------------------
# 7. Phase F (V09)：Agno 2.7.3 AgentOS 兼容矩阵真实探测
# ---------------------------------------------------------------------------

def test_phase_c_attachment_free_general_research_review_auto_team(tmp_path: Path):
    """无附件复杂多视角方案评估：自动路由至资料检索员 + 独立审查员原生 Agno Team 协作。"""
    env = _create_isolated_app(tmp_path)

    def _research_review_factory(role_or_id: str, model_ref: str):
        if role_or_id == "coordinator":
            def _ch(idx, msgs, tools):
                if idx == 0:
                    return {
                        "tool_calls": [
                            {"id": "d1", "name": "delegate_task_to_member", "arguments": {"member_id": "research-analyst", "task": "从架构与成本维度梳理微服务利弊"}}
                        ]
                    }
                if idx == 1:
                    return {
                        "tool_calls": [
                            {"id": "d2", "name": "delegate_task_to_member", "arguments": {"member_id": "review-specialist", "task": "独立审查盲区与运维风险"}}
                        ]
                    }
                return {"content": "综合建议：团队规模未过 20 人前先做模块化单体，再按瓶颈拆服务（依据 ev-01、ev-02）。"}

            return ScriptedTeamModel("coord-rr", _ch)

        if role_or_id == "research-analyst":
            def _rh(idx, msgs, tools):
                if idx == 0:
                    return {
                        "tool_calls": [
                            {
                                "id": "rn1",
                                "name": "record_research_note",
                                "arguments": {
                                    "dimension": "架构与成本",
                                    "summary": "微服务适合独立扩缩容，但前期分布式治理与链路排查成本显著上升。",
                                    "source_kind": "analysis",
                                },
                            }
                        ]
                    }
                ev_id = json.loads([m["content"] for m in msgs if m["role"] == "tool"][-1])["evidence_id"]
                return {"content": json.dumps({"findings": [{"dimension": "架构与成本", "evidence_ref": ev_id}], "evidence_refs": [ev_id], "missing": [], "status": "ok"}, ensure_ascii=False)}

            return ScriptedTeamModel("res-1", _rh)

        def _rvh(idx, msgs, tools):
            if idx == 0:
                return {"tool_calls": [{"id": "lk1", "name": "evidence_lookup", "arguments": {}}]}
            if idx == 1:
                return {
                    "tool_calls": [
                        {
                            "id": "rv1",
                            "name": "record_review_verdict",
                            "arguments": {
                                "dimension": "运维与团队边界风险",
                                "risk_or_gap": "跨服务分布式事务与灰度回滚复杂度易被低估",
                                "recommendation": "先保持模块化单体并明确领域边界",
                                "referenced_evidence_ids": "ev-01",
                            },
                        }
                    ]
                }
            ev_id = json.loads([m["content"] for m in msgs if m["role"] == "tool"][-1])["evidence_id"]
            return {"content": json.dumps({"findings": [{"dimension": "风险审查", "evidence_ref": ev_id}], "evidence_refs": [ev_id], "missing": [], "status": "ok"}, ensure_ascii=False)}

        return ScriptedTeamModel("rev-1", _rvh)

    env.team_runner.model_factory = _research_review_factory
    resp = env.client.post(
        "/ask",
        headers=_headers(),
        json={
            "query": "帮我从架构、成本和安全三个视角评估一下要不要拆微服务，列出权衡与风险",
            "session_id": "s-auto-rr",
            "attachment_ids": [],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["execution_source"] == "team_coordinate"
    assert body["s6_report"]["passed"] is True
    assert len(body["task"]["member_runs"]) == 2
    assert "ev-01" in body["response_text"] and "ev-02" in body["response_text"]


def test_phase_f_agentos_compatibility_probe_layered_on_agno_3_3_6():
    report = probe_agentos_compatibility()
    assert report.agno_version == "3.3.6"
    assert "coordinate" in report.team_modes and "tasks" in report.team_modes
    # 3.3.6 已提供 QueueConfig 接口，但当前未装 sqlalchemy 且未配独立后端，F2/F3 仍应保持未开放
    assert report.queue_config_present is True
    assert report.queue_config_source is not None
    assert report.sqlalchemy_installed is False
    assert report.mysql_scheduler_adapter_present is False
    assert report.mysql_durable_queue_adapter_present is False
    assert report.f2_durable_queue_supported is False
    assert report.f3_scheduler_supported is False
    assert len(report.notes) >= 2


def test_task_attempt_version_recording_preserves_history_and_unknown():
    from daily_agent.task_models import TaskAttempt

    fresh = TaskAttempt(attempt_id="att-new", run_id="run-new")
    assert fresh.framework_version == "agno-3.3.6"

    legacy = TaskAttempt.from_dict({"attempt_id": "att-old", "run_id": "run-old", "framework_version": "agno-2.7.3"})
    assert legacy.framework_version == "agno-2.7.3"

    missing = TaskAttempt.from_dict({"attempt_id": "att-miss", "run_id": "run-miss"})
    assert missing.framework_version == "unknown"
