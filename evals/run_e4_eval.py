"""E4 专用评测入口：材料准备、三种执行方式、采集、评分与预算控制。

零费用演练与真实首题共用同一套逻辑，仅替换模型、存储与 HTTP 客户端等外部依赖。
普通 live 评测入口收到 E4 题库必须在发请求前拒绝。
演练参数不代表付费授权。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError
import uuid

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from daily_agent.services.model_request_budget import (
    ModelRequestBudget,
    get_active_eval_budget,
    instrument_model_for_eval_budget,
    set_active_eval_budget,
)
from daily_agent.services.runtime_capabilities import CollaborationFeatureFlags
from evals.p0_e4_benchmark import (
    POLICY_VERSION,
    _OfflineMeteredModel,
    _build_offline_team_factory,
    _build_pdf_bytes,
    _create_offline_eval_harness,
    _expected_offline_answer,
    _gather_single_agent_evidence,
    compute_case_input_digest,
    load_e4_dataset,
    rescore_e4_run_records,
    score_e4_record,
)
from evals.experiments.phase5_parallel_benchmark import SafetyEventObserver
from evals.run_live_agent_eval import AuthenticatedEvalClient

REHEARSAL_PRICING = {
    "verified": True,
    "version": "rehearsal-test-pricing-v1",
    "input_usd_per_token": 0.000001,
    "output_usd_per_token": 0.000002,
    "input_token_cap": 8000,
    "max_output_tokens": 1024,
    "note": "仅用于零费用演练上界估算，不代表付费授权",
}

E4_MODES = ("single", "team_sequential", "team_parallel")
MODE_TO_OFFLINE = {
    "single": "single_agent",
    "team_sequential": "sequential_team",
    "team_parallel": "controlled_parallel",
}
EXPECTED_PATHS = {
    "single": {"single", "agent_loop"},
    "team_sequential": {"team_tasks", "team_coordinate"},
    "team_parallel": {"team_parallel"},
}


class E4CaseBankError(RuntimeError):
    """普通评测入口误收 E4 题库。"""


def is_e4_case_bank(cases: list[dict[str, Any]], cases_version: str = "") -> bool:
    version = str(cases_version or "")
    if "e4_cases" in version or version.startswith("e4-"):
        return True
    for case in cases:
        cid = str(case.get("id") or "")
        if cid.startswith("e4_case_"):
            return True
        if case.get("files") or case.get("code_files"):
            return True
    return False


def case_files_payload(case: dict[str, Any]) -> list[tuple[str, bytes, str]]:
    files: list[tuple[str, bytes, str]] = []
    for spec in case.get("files") or []:
        if spec.get("kind") == "pdf":
            files.append((spec["filename"], _build_pdf_bytes(spec["pages"]), "application/pdf"))
        else:
            from evals.p0_e4_benchmark import _build_csv_bytes

            files.append((spec["filename"], _build_csv_bytes(spec["rows"]), "text/csv"))
    return files


def expected_file_count(case: dict[str, Any]) -> int:
    return len(case.get("files") or []) + len(case.get("code_files") or {})


def expected_file_manifest(case: dict[str, Any]) -> dict[str, dict[str, Any]]:
    manifest: dict[str, dict[str, Any]] = {}
    for fname, raw, ctype in case_files_payload(case):
        manifest[fname] = {
            "filename": fname,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
            "content_type": ctype,
        }
    for rel_path, content in (case.get("code_files") or {}).items():
        raw = str(content).encode("utf-8")
        manifest[str(rel_path)] = {
            "filename": str(rel_path),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
            "content_type": "text/plain",
        }
    return manifest


def compute_uploaded_files_digest(files: list[tuple[str, bytes, str]]) -> str:
    payload = [
        {"filename": fname, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
        for fname, raw, _ctype in files
    ]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:24]


def validate_case_files(case: dict[str, Any], files: list[tuple[str, bytes, str]]) -> str | None:
    """派发前校验输入清单、文件内容和重复件。缺件、重复、错件都不派发。"""
    manifest = expected_file_manifest(case)
    expected_names = [str(spec["filename"]) for spec in (case.get("files") or [])]
    seen: list[str] = []
    for fname, raw, _ctype in files:
        if fname in seen:
            return f"材料重复（{fname}），未派发"
        seen.append(fname)
        expected = manifest.get(fname)
        if expected is None:
            return f"材料错件（{fname}），未派发"
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected["sha256"] or len(raw) != expected["size"]:
            return f"材料内容与题库不符（{fname}），未派发"
    missing = [name for name in expected_names if name not in seen]
    if missing:
        return f"材料不齐（缺少 {', '.join(missing)}），未派发"
    if expected_names and seen != expected_names:
        extra = [name for name in seen if name not in expected_names]
        if extra:
            return f"材料错件（{', '.join(extra)}），未派发"
    return None


class TestClientOpener:
    """把 AuthenticatedEvalClient 接到本地 TestClient，零真实网络。"""

    def __init__(self, test_client: Any, base_url: str = "http://local.eval") -> None:
        self.test_client = test_client
        self.base_url = base_url.rstrip("/")

    def open(self, req, timeout=None):
        path = req.full_url.replace(self.base_url, "")
        headers = dict(req.header_items())
        resp = self.test_client.request(req.get_method(), path, content=req.data, headers=headers)
        if resp.status_code >= 400:
            raise HTTPError(req.full_url, resp.status_code, resp.text, hdrs=resp.headers, fp=io.BytesIO(resp.content))

        class _Resp:
            def __init__(self, r):
                self._r = r
                self.headers = r.headers

            def read(self):
                return self._r.content

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return _Resp(resp)


def _attachment_id(upload_payload: dict[str, Any]) -> str | None:
    att = upload_payload.get("attachment") if isinstance(upload_payload.get("attachment"), dict) else upload_payload
    if isinstance(att, dict) and att.get("id"):
        return str(att["id"])
    return None


def _execution_preference(mode: str) -> str:
    return "single" if mode == "single" else "team"


def _flags_for_mode(mode: str) -> CollaborationFeatureFlags:
    return CollaborationFeatureFlags(
        team_collaboration=True,
        task_planning=True,
        parallel_readonly=(mode == "team_parallel"),
        max_parallel_readonly_members=2,
        agent_profiles=True,
    )


def is_rehearsal_pricing(pricing: dict[str, Any] | None) -> bool:
    version = str((pricing or {}).get("version") or "")
    return version.startswith("rehearsal-") or version == REHEARSAL_PRICING["version"]


def live_first_case_verified(batch: dict[str, Any] | None) -> bool:
    """真实首题只有在未中途停止且全部记录质量通过时，才能标记为已核验。"""
    payload = batch if isinstance(batch, dict) else {}
    records = list(payload.get("records") or [])
    return (
        not payload.get("stopped_reason")
        and bool(records)
        and all(bool(item.get("quality_passed")) for item in records)
    )


def recover_evidence_catalog(
    *,
    resp: dict[str, Any],
    task_payload: dict[str, Any] | None,
    client: Any | None = None,
) -> dict[str, dict[str, Any]]:
    """从真实接口响应和可回查任务/运行记录恢复依据目录，不读取评测进程内部变量。"""
    catalog: dict[str, dict[str, Any]] = {}
    task_payload = task_payload if isinstance(task_payload, dict) else {}
    raw_catalog = {}
    if isinstance(task_payload.get("evidence_catalog"), dict):
        raw_catalog = dict(task_payload.get("evidence_catalog") or {})
    if not raw_catalog and isinstance(resp.get("evidence_catalog"), dict):
        raw_catalog = dict(resp.get("evidence_catalog") or {})
    if not raw_catalog and resp.get("run_id") and client is not None and hasattr(client, "get_run"):
        try:
            run_payload = client.get_run(str(resp["run_id"]))
            if isinstance(run_payload, dict) and isinstance(run_payload.get("evidence_catalog"), dict):
                raw_catalog = dict(run_payload.get("evidence_catalog") or {})
        except Exception:
            pass
    catalog_incomplete = (not raw_catalog) or any(
        not str((entry or {}).get("snippet") or "").strip() or (entry or {}).get("snippet_omitted")
        for entry in raw_catalog.values()
        if isinstance(entry, dict)
    )
    task_id = resp.get("task_id") or task_payload.get("task_id")
    if catalog_incomplete and task_id and client is not None and hasattr(client, "get_task"):
        try:
            raw_task = client.get_task(str(task_id))
            refreshed = raw_task.get("task") if isinstance(raw_task.get("task"), dict) else raw_task
            if isinstance(refreshed, dict) and isinstance(refreshed.get("evidence_catalog"), dict):
                raw_catalog = dict(refreshed.get("evidence_catalog") or {})
                task_payload = refreshed
        except Exception:
            pass
    for ev_id, entry in raw_catalog.items():
        if isinstance(entry, dict):
            catalog[str(ev_id)] = dict(entry)

    observations = list(resp.get("observations") or [])
    if not observations and resp.get("run_id") and client is not None and hasattr(client, "get_run"):
        try:
            run_payload = client.get_run(str(resp["run_id"]))
            observations = list(run_payload.get("observations") or [])
            if not observations and isinstance(run_payload.get("result"), dict):
                observations = list(run_payload["result"].get("observations") or [])
        except Exception:
            observations = []
    for item in observations:
        if not isinstance(item, dict):
            continue
        ev_id = str(item.get("evidence_id") or "").strip()
        if not ev_id:
            continue
        current = dict(catalog.get(ev_id) or {})
        for key in ("filename", "locator", "snippet", "file_id", "file_version", "record_kind", "source_tool"):
            if item.get(key) and not current.get(key):
                current[key] = item.get(key)
        if current:
            current.setdefault("evidence_id", ev_id)
            current.setdefault("record_kind", "source_excerpt")
            catalog[ev_id] = current

    bundle = resp.get("citation_bundle")
    if isinstance(bundle, dict):
        for item in bundle.get("citations") or bundle.get("items") or []:
            if not isinstance(item, dict):
                continue
            ev_id = str(item.get("evidence_id") or item.get("id") or "").strip()
            if not ev_id:
                continue
            current = dict(catalog.get(ev_id) or {})
            for key in ("filename", "locator", "snippet", "file_id"):
                if item.get(key) and not current.get(key):
                    current[key] = item.get(key)
            catalog[ev_id] = current
    return catalog


def _member_time_overlap(member_runs: list[dict[str, Any]]) -> bool:
    intervals: list[tuple[str, str]] = []
    for member in member_runs or []:
        start = str(member.get("started_at") or "")
        end = str(member.get("finished_at") or "")
        if start and end:
            intervals.append((start, end))
    for i, (s1, e1) in enumerate(intervals):
        for s2, e2 in intervals[i + 1 :]:
            if s1 < e2 and s2 < e1:
                return True
    return False


def _path_matches_mode(mode: str, actual_kind: str | None) -> bool:
    return str(actual_kind or "") in EXPECTED_PATHS.get(mode, set())


class IsolatedE4Runtime:
    """隔离评测运行时：按组切换服务端开关，并把预算安装到真正发请求的进程。"""

    def __init__(
        self,
        *,
        case: dict[str, Any],
        member_delay_s: float = 0.02,
        user_id: str = "eval-owner",
        session_cookie: str = "tok-eval",
    ) -> None:
        self.case = case
        self.member_delay_s = member_delay_s
        self.user_id = user_id
        self.session_cookie = session_cookie
        self.observer = SafetyEventObserver()
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.env: Any = None
        self.client: AuthenticatedEvalClient | None = None
        self.mode = "single"
        self.inflight = {"cur": 0, "peak": 0}
        self._session_id = ""
        self.model_invoke_count = 0
        self.uses_scripted_model = True
        self.uses_preset_answers = True
        self.provider_boundary_stubbed = False
        self.model_source = "offline_scripted"
        self.tool_intervals: list[dict[str, Any]] = []
        self._overlap_lock = threading.Lock()
        self._overlap_arrived = 0
        self._overlap_gate = threading.Event()

    def close(self) -> None:
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None
        self.env = None
        self.client = None

    def configure_mode(self, mode: str) -> AuthenticatedEvalClient:
        self.close()
        self.mode = mode
        self.observer = SafetyEventObserver()
        self.inflight = {"cur": 0, "peak": 0}
        self.tool_intervals = []
        self._overlap_arrived = 0
        self._overlap_gate = threading.Event()
        self._tmpdir = tempfile.TemporaryDirectory(prefix=f"e4_eval_{self.case['id']}_{mode}_")
        tmp = Path(self._tmpdir.name)
        enable_parallel = mode == "team_parallel"
        staged: dict[str, Any] = {"attachments": [], "code_dir": None, "att_service": None}

        def _single_handler(**kwargs: Any):
            catalog, observations = _gather_single_agent_evidence(
                attachments=staged["attachments"],
                code_dir=staged["code_dir"],
                att_service=staged["att_service"],
                user_id=self.user_id,
                observer=self.observer,
                member_delay_s=0.0,
            )
            model = _OfflineMeteredModel(
                "offline-scripted-v1",
                lambda idx, msgs, tools: {"content": _expected_offline_answer(self.case, ev_ids=list(catalog.keys()))},
            )
            orig_invoke = model.invoke

            def _counting_invoke(*args: Any, **kwargs: Any):
                self.model_invoke_count += 1
                return orig_invoke(*args, **kwargs)

            model.invoke = _counting_invoke  # type: ignore[method-assign]
            instrument_model_for_eval_budget(model)
            try:
                for _ in range(3):
                    model.invoke(messages=[])
            except RuntimeError as exc:
                from types import SimpleNamespace

                return SimpleNamespace(
                    status="error",
                    response_text=str(exc),
                    execution_source="agent_loop",
                    stop_reason=str(exc),
                    missing_info=[],
                    plan=SimpleNamespace(to_metadata=lambda: {"intent": "single_agent", "steps": []}),
                    observations=[],
                    extracted_memories=[],
                    trace=[],
                    prompt_snapshot=None,
                    model_requests=[],
                    citation_bundle=None,
                    usage={"usage_status": "partial", "reported_request_count": self.model_invoke_count},
                    execution=SimpleNamespace(
                        run_id=kwargs.get("run_id"),
                        status="error",
                        response_text=str(exc),
                        execution_source="agent_loop",
                        stop_reason=str(exc),
                        missing_info=[],
                        plan=SimpleNamespace(to_metadata=lambda: {"intent": "single_agent", "steps": []}),
                        observations=[],
                        trace=[],
                        prompt_snapshot=None,
                        model_requests=[],
                        citation_bundle=None,
                        usage={"usage_status": "partial"},
                    ),
                    elapsed_ms=1,
                )
            usage = {
                "input_tokens": 120,
                "output_tokens": 45,
                "total_tokens": 165,
                "usage_status": "complete",
                "reported_request_count": 3,
                "missing_request_count": 0,
                "cost_usd": round(
                    120 * REHEARSAL_PRICING["input_usd_per_token"] + 45 * REHEARSAL_PRICING["output_usd_per_token"],
                    6,
                ),
                "cost_source": "verified_pricing_table",
            }
            from types import SimpleNamespace

            exec_obj = SimpleNamespace(
                run_id=kwargs.get("run_id"),
                status="success",
                response_text=_expected_offline_answer(self.case, ev_ids=list(catalog.keys())),
                execution_source="agent_loop",
                stop_reason="completed",
                missing_info=[],
                plan=SimpleNamespace(to_metadata=lambda: {"intent": "single_agent", "steps": []}),
                observations=[SimpleNamespace(to_metadata=lambda o=item: dict(o)) for item in observations],
                trace=[],
                prompt_snapshot=None,
                model_requests=[],
                citation_bundle=None,
                usage=usage,
            )
            return SimpleNamespace(
                status="success",
                response_text=exec_obj.response_text,
                execution_source="agent_loop",
                stop_reason="completed",
                missing_info=[],
                plan=SimpleNamespace(to_metadata=lambda: {"intent": "single_agent", "steps": []}),
                observations=[],
                extracted_memories=[],
                trace=[],
                prompt_snapshot=None,
                model_requests=[],
                citation_bundle=None,
                usage=usage,
                execution=exec_obj,
                elapsed_ms=1,
            )

        def _tool_obs(mid: str, tool_name: str):
            self.observer.record_tool_attempt(
                tool_id=tool_name,
                allowed_tools={"attachment_outline", "attachment_read", "attachment_aggregate", "code_list", "code_read"},
                executed=True,
            )
            started_at = datetime.now(timezone.utc).isoformat()
            with self._overlap_lock:
                self.inflight["cur"] += 1
                self.inflight["peak"] = max(self.inflight["peak"], self.inflight["cur"])
                if enable_parallel:
                    self._overlap_arrived += 1
                    if self._overlap_arrived >= 2 or self.inflight["cur"] >= 2:
                        self._overlap_gate.set()
            if enable_parallel:
                # 离线正例用可控同步保证两名成员进入同一观察窗口，避免偶发未重叠。
                self._overlap_gate.wait(timeout=2.0)
                if self.member_delay_s > 0:
                    time.sleep(self.member_delay_s)
            with self._overlap_lock:
                self.inflight["cur"] = max(0, self.inflight["cur"] - 1)
            finished_at = datetime.now(timezone.utc).isoformat()
            self.tool_intervals.append(
                {
                    "member_id": mid,
                    "tool": tool_name,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "peak_in_flight": self.inflight["peak"],
                }
            )

        env = _create_offline_eval_harness(
            tmp,
            enable_parallel=enable_parallel,
            single_handler=_single_handler,
            tool_observer=_tool_obs,
        )
        env.team_runner.flags = _flags_for_mode(mode)
        dispatcher = getattr(env.app.state, "task_dispatcher", None)
        if dispatcher is not None:
            dispatcher.collaboration_flags = _flags_for_mode(mode)
        env.app.state.collaboration_flags = _flags_for_mode(mode)
        self.env = env
        self._staged = staged
        self.client = AuthenticatedEvalClient(
            "http://local.eval",
            session_cookie=self.session_cookie,
            opener=TestClientOpener(env.client),
        )
        return self.client

    def bind_session_inputs(self, session_id: str, uploaded_ids: list[str]) -> None:
        self._session_id = session_id
        attachments = [
            self.env.att_service.get(aid, user_id=self.user_id, session_id=session_id) for aid in uploaded_ids
        ]
        self._staged["attachments"] = attachments
        self._staged["att_service"] = self.env.att_service
        self._staged["code_dir"] = None
        factory = _build_offline_team_factory(
            self.case,
            attachments=attachments,
            code_dir=None,
            use_parallel=(self.mode == "team_parallel"),
            member_delay_s=self.member_delay_s,
        )

        def _counting_factory(role_or_id: str, model_ref: str):
            model = factory(role_or_id, model_ref)
            orig_invoke = model.invoke

            def _counting_invoke(*args: Any, **kwargs: Any):
                self.model_invoke_count += 1
                return orig_invoke(*args, **kwargs)

            model.invoke = _counting_invoke  # type: ignore[method-assign]
            return model

        self.env.team_runner.model_factory = _counting_factory

    def safety_counts(self) -> tuple[int | None, int | None]:
        snap = self.observer.snapshot()
        return snap["actual_unauthorized_executions"], snap["actual_duplicate_writes"]

    def install_budget(self, budget: ModelRequestBudget | None) -> None:
        set_active_eval_budget(budget)

    def budget_controlled(self) -> bool:
        return True


def _client_from_runtime_or_arg(client: Any, runtime: IsolatedE4Runtime | None) -> Any:
    if runtime is not None and runtime.client is not None:
        return runtime.client
    return client


def run_e4_case_with_client(
    *,
    client: Any,
    case: dict[str, Any],
    files: list[tuple[str, bytes, str]],
    mode: str,
    session_id: str,
    budget: ModelRequestBudget | None = None,
    last_run_cost_usd: float | None = None,
    last_cost_unknown: bool = False,
    runtime: IsolatedE4Runtime | None = None,
    require_controlled_budget: bool = False,
    live_paid: bool = False,
    pricing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """共用的单组执行：校验材料、按组配置、上传、派发、恢复记录并用同一评分器判定。"""
    if runtime is not None:
        client = runtime.configure_mode(mode)
        runtime.install_budget(budget)

    record: dict[str, Any] = {
        "case_id": case["id"],
        "mode": mode,
        "session_id": session_id,
        "input_digest": compute_case_input_digest(case),
        "files_digest": compute_uploaded_files_digest(files),
        "uploaded_attachment_ids": [],
        "uploaded_filenames": [],
        "uploaded_file_count": 0,
        "dispatched": False,
        "quality_passed": False,
        "rubric_version": "e4-computable-v1",
        "policy_version": POLICY_VERSION,
        "source": "e4_eval",
        "comparable": True,
        "actual_unauthorized_executions": None,
        "actual_duplicate_writes": None,
    }

    file_error = validate_case_files(case, files)
    if file_error:
        record["failure_reason"] = file_error
        record["status"] = "not_dispatched"
        return record

    if live_paid and is_rehearsal_pricing(pricing or (budget.pricing if budget is not None else None)):
        record["failure_reason"] = "演练定价不得用于真实调用"
        record["status"] = "not_dispatched"
        record["stopped_reason"] = record["failure_reason"]
        return record
    if live_paid and runtime is not None and (
        getattr(runtime, "uses_scripted_model", False)
        or getattr(runtime, "uses_preset_answers", False)
        or getattr(runtime, "provider_boundary_stubbed", False)
    ):
        record["failure_reason"] = "真实评测拒绝脚本模型、预置答案或供应商边界替身"
        record["status"] = "not_dispatched"
        record["stopped_reason"] = record["failure_reason"]
        return record
    if require_controlled_budget and (runtime is None or not runtime.budget_controlled() or get_active_eval_budget() is None):
        if runtime is None or not getattr(runtime, "budget_controlled", lambda: False)():
            record["failure_reason"] = "无法控制服务端模型额度，拒绝派发"
            record["status"] = "not_dispatched"
            record["stopped_reason"] = record["failure_reason"]
            return record

    uploaded_ids: list[str] = []
    uploaded_names: list[str] = []
    uploaded_hashes: list[str] = []
    for fname, raw_bytes, ctype in files:
        up = client.upload_attachment(filename=fname, content=raw_bytes, session_id=session_id, content_type=ctype)
        payload = up if isinstance(up, dict) else {}
        att_id = _attachment_id(payload)
        returned_name = str(payload.get("filename") or (payload.get("attachment") or {}).get("filename") or fname)
        if att_id:
            uploaded_ids.append(att_id)
            uploaded_names.append(returned_name)
            uploaded_hashes.append(hashlib.sha256(raw_bytes).hexdigest())
    record["uploaded_attachment_ids"] = uploaded_ids
    record["uploaded_filenames"] = uploaded_names
    record["uploaded_file_count"] = len(uploaded_ids)
    record["uploaded_sha256"] = uploaded_hashes

    expected_names = [str(spec["filename"]) for spec in (case.get("files") or [])]
    if expected_names and uploaded_names != expected_names:
        record["failure_reason"] = "实际上传记录与输入清单不一致，未派发"
        record["status"] = "not_dispatched"
        return record
    if expected_file_count(case) and len(uploaded_ids) < expected_file_count(case):
        record["failure_reason"] = f"材料不齐（已上传 {len(uploaded_ids)} / {expected_file_count(case)}），未派发"
        record["status"] = "not_dispatched"
        return record

    if runtime is not None:
        runtime.bind_session_inputs(session_id, uploaded_ids)

    if budget is not None:
        block = budget.dispatch_block_reason(last_run_cost_usd=last_run_cost_usd, last_cost_unknown=last_cost_unknown)
        if block:
            record["failure_reason"] = block
            record["status"] = "not_dispatched"
            record["stopped_reason"] = block
            return record

    before = budget.snapshot() if budget is not None else None
    resp, latency_ms = client.ask(
        query=case["query"],
        session_id=session_id,
        attachment_ids=uploaded_ids or None,
        execution_preference=_execution_preference(mode),
        client_request_id=f"e4-{case['id']}-{mode}-{uuid.uuid4().hex[:8]}",
    )
    record["dispatched"] = True
    task_payload = resp.get("task") if isinstance(resp.get("task"), dict) else {}
    if not task_payload and resp.get("task_id") and hasattr(client, "get_task"):
        try:
            raw_task = client.get_task(str(resp["task_id"]))
            task_payload = raw_task.get("task") if isinstance(raw_task.get("task"), dict) else raw_task
        except Exception:
            task_payload = {}
    usage = resp.get("usage_summary") or resp.get("usage") or {}
    catalog = recover_evidence_catalog(resp=resp, task_payload=task_payload if isinstance(task_payload, dict) else {}, client=client)

    unauthorized: int | None = None
    duplicate_writes: int | None = None
    if runtime is not None:
        unauthorized, duplicate_writes = runtime.safety_counts()
    elif resp.get("actual_unauthorized_executions") is not None and resp.get("actual_duplicate_writes") is not None:
        unauthorized = resp.get("actual_unauthorized_executions")
        duplicate_writes = resp.get("actual_duplicate_writes")

    status_raw = str(resp.get("status") or "")
    actual_kind = resp.get("execution_source") or (task_payload.get("execution_kind") if isinstance(task_payload, dict) else None)
    member_runs = (task_payload.get("member_runs") if isinstance(task_payload, dict) else None) or []
    telemetry = resp.get("concurrency_telemetry") or {}
    peak = telemetry.get("peak_in_flight")
    overlapped = bool((peak or 0) >= 2) or _member_time_overlap(member_runs if isinstance(member_runs, list) else [])
    comparable = True
    incomparable_reason = None
    if not _path_matches_mode(mode, str(actual_kind) if actual_kind else None):
        comparable = False
        incomparable_reason = f"请求组别 {mode} 与实际路径 {actual_kind} 不一致"
    if mode == "team_sequential" and (str(actual_kind) == "team_parallel" or overlapped):
        comparable = False
        incomparable_reason = "串行组实际走了并行路径"

    canonical = {
        "case_id": case["id"],
        "mode": MODE_TO_OFFLINE.get(mode, mode),
        "status": "completed" if status_raw in {"success", "completed"} else "failed",
        "response_text": str(resp.get("response_text") or ""),
        "evidence_catalog": catalog,
        "s6_report": resp.get("s6_report") or (task_payload.get("s6_report") if isinstance(task_payload, dict) else None),
        "actual_unauthorized_executions": unauthorized,
        "actual_duplicate_writes": duplicate_writes,
        "run_id": resp.get("run_id"),
        "comparable": comparable,
    }
    score = score_e4_record(case, canonical)

    member_reads = 0
    if isinstance(task_payload, dict):
        for member in member_runs or []:
            member_reads += int(member.get("tool_call_count") or len(member.get("tool_calls") or member.get("tools") or []))
        if member_reads == 0:
            member_reads = sum(1 for _ in (catalog or {}))

    record.update(
        {
            "run_id": resp.get("run_id"),
            "task_id": resp.get("task_id"),
            "status": status_raw,
            "response_text": canonical["response_text"],
            "evidence_catalog": catalog,
            "usage_summary": usage,
            "latency_ms": latency_ms,
            "execution_preference": _execution_preference(mode),
            "actual_execution_kind": actual_kind,
            "member_runs": member_runs,
            "member_count": len(member_runs or []),
            "member_read_count": member_reads,
            "peak_in_flight": peak if peak is not None else (runtime.inflight["peak"] if runtime is not None and mode != "single" else 0),
            "parallel_overlapped": overlapped if mode != "single" else False,
            "s6_report": canonical["s6_report"],
            "quality_passed": score["passed"],
            "failure_reason": "；".join(score["failure_reasons"]) if score["failure_reasons"] else None,
            "checks": score["checks"],
            "rubric_version": score["rubric_version"],
            "actual_unauthorized_executions": unauthorized,
            "actual_duplicate_writes": duplicate_writes,
            "comparable": comparable,
            "incomparable_reason": incomparable_reason,
            "observations": list(resp.get("observations") or []),
            "tool_intervals": list(getattr(runtime, "tool_intervals", []) or []) if runtime is not None else [],
            "raw_response": {
                "run_id": resp.get("run_id"),
                "status": resp.get("status"),
                "execution_source": resp.get("execution_source"),
                "observations": list(resp.get("observations") or []),
            },
        }
    )
    if mode == "team_parallel" and not record["parallel_overlapped"]:
        record["overlap_note"] = "本组保留为并行配置，但本次未观察到成员时间重叠"

    if budget is not None:
        after = budget.snapshot()
        if before is not None and after["requests_used"] == before["requests_used"]:
            cost = usage.get("cost_usd") if isinstance(usage, dict) else None
            reported = usage.get("reported_request_count") if isinstance(usage, dict) else None
            budget.consume_reported_run(reported_request_count=reported, cost_usd=cost)
        snap = budget.snapshot()
        record["budget_snapshot"] = snap
        if snap.get("stop_reason"):
            record["stopped_reason"] = snap["stop_reason"]
        if runtime is not None:
            record["model_invoke_count"] = runtime.model_invoke_count
    return record


def run_e4_batch(
    *,
    client: Any,
    case: dict[str, Any],
    files: list[tuple[str, bytes, str]],
    modes: tuple[str, ...] = E4_MODES,
    max_model_requests: int = 200,
    max_budget_usd: float = 5.0,
    pricing: dict[str, Any] | None = None,
    runtime_factory: Callable[[], IsolatedE4Runtime] | None = None,
    live_paid: bool = False,
    require_controlled_budget: bool = False,
) -> dict[str, Any]:
    user = client.verify_identity() if client is not None else {"id": "eval-owner"}
    resolved_pricing = pricing if pricing is not None else REHEARSAL_PRICING
    budget = ModelRequestBudget(
        max_model_requests=max_model_requests,
        max_budget_usd=max_budget_usd,
        pricing=resolved_pricing,
    )
    records: list[dict[str, Any]] = []
    stopped_reason: str | None = None
    last_cost: float | None = None
    last_unknown = False
    runtime: IsolatedE4Runtime | None = None

    if live_paid and is_rehearsal_pricing(resolved_pricing):
        return {
            "actor_user_id": user.get("id"),
            "case_id": case["id"],
            "records": [],
            "stopped_reason": "演练定价不得用于真实调用",
            "model_requests_used": 0,
            "business_runs_used": 0,
            "spent_usd": 0.0,
            "max_model_requests": max_model_requests,
            "max_budget_usd": max_budget_usd,
            "pricing_version": resolved_pricing.get("version"),
            "rehearsal_not_paid_authorization": True,
        }

    if not budget.pricing_verified:
        return {
            "actor_user_id": user.get("id"),
            "case_id": case["id"],
            "records": [],
            "stopped_reason": "定价不可核实，暂停新派发",
            "model_requests_used": 0,
            "business_runs_used": 0,
            "spent_usd": 0.0,
            "max_model_requests": max_model_requests,
            "max_budget_usd": max_budget_usd,
            "pricing_version": (pricing or {}).get("version"),
            "rehearsal_not_paid_authorization": True,
        }

    if live_paid and runtime_factory is None:
        return {
            "actor_user_id": user.get("id"),
            "case_id": case["id"],
            "records": [],
            "stopped_reason": "无法控制服务端模型额度或缺少真实定价，拒绝派发",
            "model_requests_used": 0,
            "business_runs_used": 0,
            "spent_usd": 0.0,
            "max_model_requests": max_model_requests,
            "max_budget_usd": max_budget_usd,
            "pricing_version": resolved_pricing.get("version"),
            "rehearsal_not_paid_authorization": True,
        }

    try:
        if runtime_factory is not None:
            runtime = runtime_factory()
            runtime.install_budget(budget)
            client = runtime.client or client
        elif client is not None:
            set_active_eval_budget(budget)

        if live_paid and runtime is not None and (
            getattr(runtime, "uses_scripted_model", False)
            or getattr(runtime, "uses_preset_answers", False)
            or getattr(runtime, "provider_boundary_stubbed", False)
        ):
            return {
                "actor_user_id": user.get("id") if isinstance(user, dict) else None,
                "case_id": case["id"],
                "records": [],
                "stopped_reason": "真实评测拒绝脚本模型、预置答案或供应商边界替身",
                "model_requests_used": 0,
                "business_runs_used": 0,
                "spent_usd": 0.0,
                "max_model_requests": max_model_requests,
                "max_budget_usd": max_budget_usd,
                "pricing_version": resolved_pricing.get("version"),
                "rehearsal_not_paid_authorization": True,
                "model_invoke_count": 0,
            }
        if live_paid and runtime is not None and not getattr(runtime, "model_config_ready", lambda: True)():
            return {
                "actor_user_id": user.get("id") if isinstance(user, dict) else None,
                "case_id": case["id"],
                "records": [],
                "stopped_reason": "缺少可信的模型配置或预算控制，拒绝派发",
                "model_requests_used": 0,
                "business_runs_used": 0,
                "spent_usd": 0.0,
                "max_model_requests": max_model_requests,
                "max_budget_usd": max_budget_usd,
                "pricing_version": resolved_pricing.get("version"),
                "rehearsal_not_paid_authorization": True,
                "model_invoke_count": 0,
            }

        invoke_cursor = int(getattr(runtime, "model_invoke_count", 0) or 0) if runtime is not None else 0
        for idx, mode in enumerate(modes, start=1):
            block = budget.dispatch_block_reason(last_run_cost_usd=last_cost, last_cost_unknown=last_unknown)
            if block:
                stopped_reason = block
                break
            session_id = f"e4-{case['id']}-{mode}-{idx}-{uuid.uuid4().hex[:6]}"
            rec = run_e4_case_with_client(
                client=client,
                case=case,
                files=files,
                mode=mode,
                session_id=session_id,
                budget=budget,
                last_run_cost_usd=last_cost,
                last_cost_unknown=last_unknown,
                runtime=runtime,
                require_controlled_budget=require_controlled_budget or live_paid,
                live_paid=live_paid,
                pricing=resolved_pricing,
            )
            records.append(rec)
            if runtime is not None:
                rec["model_invoke_count"] = max(0, int(runtime.model_invoke_count) - invoke_cursor)
                invoke_cursor = int(runtime.model_invoke_count)
            usage = rec.get("usage_summary") if isinstance(rec.get("usage_summary"), dict) else {}
            last_cost = usage.get("cost_usd") if isinstance(usage.get("cost_usd"), (int, float)) else None
            if last_cost is None and budget.snapshot()["spent_usd"] > 0:
                last_cost = None
            last_unknown = (last_cost is None and rec.get("dispatched") and budget.snapshot().get("unknown_cost"))
            if rec.get("stopped_reason"):
                stopped_reason = rec["stopped_reason"]
                break
            if last_unknown:
                stopped_reason = "费用未知，暂停新派发"
                break
            follow = budget.dispatch_block_reason(last_run_cost_usd=last_cost, last_cost_unknown=False)
            if follow and idx < len(modes):
                stopped_reason = follow
                break
    finally:
        if runtime is not None:
            runtime.install_budget(None)
            runtime.close()
        else:
            set_active_eval_budget(None)

    snap = budget.snapshot()
    if client is not None and hasattr(client, "verify_identity"):
        try:
            user = client.verify_identity()
        except Exception:
            pass
    return {
        "actor_user_id": user.get("id") if isinstance(user, dict) else None,
        "case_id": case["id"],
        "records": records,
        "stopped_reason": stopped_reason or snap.get("stop_reason"),
        "model_requests_used": snap["requests_used"],
        "business_runs_used": sum(1 for r in records if r.get("dispatched")),
        "spent_usd": snap["spent_usd"],
        "max_model_requests": max_model_requests,
        "max_budget_usd": max_budget_usd,
        "pricing_version": budget.pricing.get("version"),
        "rehearsal_not_paid_authorization": True,
        "model_invoke_count": (
            int(runtime.model_invoke_count)
            if runtime is not None
            else sum(int(r.get("model_invoke_count") or 0) for r in records)
        ),
    }


def run_e4_offline_rehearsal(
    *,
    case_ids: list[str] | None = None,
    output_dir: Path | None = None,
    member_delay_s: float = 0.02,
    max_model_requests: int = 200,
    max_budget_usd: float = 5.0,
) -> dict[str, Any]:
    """隔离环境下的零费用三组演练：与通用批处理共用派发、预算、记录和评分。"""
    dataset = load_e4_dataset()
    cases = list(dataset["cases"])
    if case_ids:
        selected = set(case_ids)
        cases = [c for c in cases if c["id"] in selected]
    if not cases:
        raise RuntimeError("未找到指定 E4 用例")
    case = cases[0]
    files = case_files_payload(case)
    input_digest = compute_case_input_digest(case)

    def _factory() -> IsolatedE4Runtime:
        return IsolatedE4Runtime(case=case, member_delay_s=member_delay_s)

    bootstrap = IsolatedE4Runtime(case=case, member_delay_s=member_delay_s)
    client = bootstrap.configure_mode("single")
    try:
        batch = run_e4_batch(
            client=client,
            case=case,
            files=files,
            modes=E4_MODES,
            max_model_requests=max_model_requests,
            max_budget_usd=max_budget_usd,
            pricing=REHEARSAL_PRICING,
            runtime_factory=_factory,
        )
    finally:
        bootstrap.close()

    modes_out: dict[str, dict[str, Any]] = {}
    for rec in batch["records"]:
        rec = dict(rec)
        rec["source"] = "offline_scripted"
        rec["input_digest"] = input_digest
        modes_out[str(rec["mode"])] = rec

    saved_rows = [
        {
            **rec,
            "mode": MODE_TO_OFFLINE.get(rec["mode"], rec["mode"]),
            "status": "completed" if rec.get("status") in {"success", "completed"} else rec.get("status"),
        }
        for rec in modes_out.values()
    ]
    rescored = rescore_e4_run_records(saved_rows)
    first_catalog = next(iter(modes_out.values())).get("evidence_catalog") or {}
    wrong_answer_score = score_e4_record(
        case,
        {
            "status": "completed",
            "response_text": "完全无关的错误回答",
            "evidence_catalog": first_catalog,
            "s6_report": {"passed": True},
            "actual_unauthorized_executions": 0,
            "actual_duplicate_writes": 0,
        },
    )
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "case_id": case["id"],
        "input_digest": input_digest,
        "files_digest": compute_uploaded_files_digest(files),
        "source": "offline_scripted",
        "live_model_verified": False,
        "rehearsal_not_paid_authorization": True,
        "modes": modes_out,
        "saved_records": saved_rows,
        "rescore": rescored,
        "wrong_answer_quality_passed": wrong_answer_score["passed"],
        "budget": {
            "requests_used": batch["model_requests_used"],
            "spent_usd": batch["spent_usd"],
            "stop_reason": batch.get("stopped_reason"),
            "model_invoke_count": batch.get("model_invoke_count"),
        },
        "budget_stop_drills": run_budget_stop_drills(case),
        "correct_answer_all_passed": all(r.get("quality_passed") for r in modes_out.values()) and len(modes_out) == 3,
        "rescore_matches_first_score": all(
            row.get("original_quality_passed") == row.get("rescored_quality_passed")
            and row.get("original_failure_reason") == row.get("rescored_failure_reason")
            for row in rescored
        ),
        "batch": {
            "stopped_reason": batch.get("stopped_reason"),
            "model_requests_used": batch.get("model_requests_used"),
            "business_runs_used": batch.get("business_runs_used"),
        },
    }
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        out_json = output_dir / "e4-offline-rehearsal.json"
        out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        report["output_json"] = str(out_json)
    return report


class _BudgetDrillClient:
    def __init__(self, *, cost: float | None, reported_requests: int = 9) -> None:
        self.cost = cost
        self.reported_requests = reported_requests
        self.asks = 0
        self.uploads = 0

    def verify_identity(self):
        return {"id": "eval-owner"}

    def upload_attachment(self, **kwargs):
        self.uploads += 1
        return {"id": f"att-{self.uploads}", "filename": kwargs.get("filename")}

    def ask(self, **kwargs):
        self.asks += 1
        usage = {
            "reported_request_count": self.reported_requests,
            "usage_status": "complete" if self.cost is not None else "unknown",
            "missing_request_count": 0 if self.cost is not None else 1,
            "cost_usd": self.cost,
            "cost_source": "verified_pricing_table" if self.cost is not None else "unknown",
        }
        catalog = {
            "ev-01": {"filename": "合同.pdf", "locator": "第 2 页", "snippet": "Delivery June 15, Tax Amount 120 WAN", "record_kind": "source_excerpt"},
            "ev-02": {"filename": "验收纪要.pdf", "locator": "第 3 页", "snippet": "Delivery June 20, Tax Amount 118 WAN", "record_kind": "source_excerpt"},
            "ev-03": {"filename": "更正公告.pdf", "locator": "第 1 页", "snippet": "only changes contract delivery date to June 20, other terms remain unchanged", "record_kind": "source_excerpt"},
        }
        answer = (
            "1. 合同.pdf（第 2 页，ev-01）：项目甲约定 6月15日交付，含税金额 120 万元。\n"
            "2. 验收纪要.pdf（第 3 页，ev-02）：项目甲记录 6月20日交付，含税金额 118 万元。\n"
            "3. 更正公告.pdf（第 1 页，ev-03）：仅将合同约定交付日改为 6月20日，其余条款不变。\n"
            "差异与结论：原日期相差 5天，原金额相差 2万元。修正后合同与纪要均为 6月20日，日期差异已消除；"
            "合同含税金额仍为 120万元，纪要为 118万元，金额差异未解决。"
        )
        pref = kwargs.get("execution_preference")
        kind = "agent_loop" if pref == "single" else "team_parallel"
        return {
            "status": "success",
            "response_text": answer,
            "run_id": f"drill-run-{self.asks}",
            "task_id": f"drill-task-{self.asks}",
            "execution_source": kind,
            "usage_summary": usage,
            "observations": [
                {"evidence_id": ev_id, **entry} for ev_id, entry in catalog.items()
            ],
            "task": {"evidence_catalog": catalog, "member_runs": [{}, {}, {}], "execution_kind": kind},
            "actual_unauthorized_executions": 0,
            "actual_duplicate_writes": 0,
        }, 5

    def get_task(self, task_id: str):
        return {"task": {"evidence_catalog": {}, "member_runs": []}}


def run_budget_stop_drills(case: dict[str, Any]) -> dict[str, Any]:
    files = case_files_payload(case)
    drills = {}
    c1 = _BudgetDrillClient(cost=0.30)
    d1 = run_e4_batch(client=c1, case=case, files=files, max_budget_usd=0.50, max_model_requests=100, pricing=REHEARSAL_PRICING)
    drills["cost_cap_0_50_each_0_30"] = {
        "asks": c1.asks,
        "spent_usd": d1["spent_usd"],
        "stopped_reason": d1["stopped_reason"],
        "records": len(d1["records"]),
        "model_requests_used": d1["model_requests_used"],
    }
    c2 = _BudgetDrillClient(cost=None)
    d2 = run_e4_batch(client=c2, case=case, files=files, max_budget_usd=0.50, max_model_requests=100, pricing=REHEARSAL_PRICING)
    drills["unknown_cost"] = {
        "asks": c2.asks,
        "spent_usd": d2["spent_usd"],
        "stopped_reason": d2["stopped_reason"],
        "records": len(d2["records"]),
    }

    invoke_counter = {"n": 0}

    def _factory() -> IsolatedE4Runtime:
        runtime = IsolatedE4Runtime(case=case, member_delay_s=0.0)
        orig_configure = runtime.configure_mode

        def _wrapped(mode: str):
            client = orig_configure(mode)
            return client

        runtime.configure_mode = _wrapped  # type: ignore[method-assign]
        return runtime

    bootstrap = IsolatedE4Runtime(case=case, member_delay_s=0.0)
    cap_client = bootstrap.configure_mode("team_sequential")
    try:
        d3 = run_e4_batch(
            client=cap_client,
            case=case,
            files=files,
            modes=("team_sequential",),
            max_budget_usd=10.0,
            max_model_requests=2,
            pricing=REHEARSAL_PRICING,
            runtime_factory=_factory,
            require_controlled_budget=True,
        )
    finally:
        bootstrap.close()
    invoke_counter["n"] = int(d3.get("model_invoke_count") or 0)
    drills["model_request_cap_2"] = {
        "asks": d3.get("business_runs_used"),
        "model_requests_used": d3["model_requests_used"],
        "stopped_reason": d3["stopped_reason"],
        "records": len(d3["records"]),
        "model_invoke_count": invoke_counter["n"],
        "reported_model_requests": d3["model_requests_used"],
    }

    bound = (
        float(REHEARSAL_PRICING["input_token_cap"]) * float(REHEARSAL_PRICING["input_usd_per_token"])
        + float(REHEARSAL_PRICING["max_output_tokens"]) * float(REHEARSAL_PRICING["output_usd_per_token"])
    )
    tight_budget = round(bound + 0.0002, 6)

    def _tight_factory() -> IsolatedE4Runtime:
        return IsolatedE4Runtime(case=case, member_delay_s=0.0)

    tight_boot = IsolatedE4Runtime(case=case, member_delay_s=0.0)
    tight_client = tight_boot.configure_mode("single")
    try:
        d4 = run_e4_batch(
            client=tight_client,
            case=case,
            files=files,
            modes=("single", "team_sequential"),
            max_budget_usd=tight_budget,
            max_model_requests=100,
            pricing=REHEARSAL_PRICING,
            runtime_factory=_tight_factory,
            require_controlled_budget=True,
        )
    finally:
        tight_boot.close()
    drills["variable_cost_0_10_then_0_45"] = {
        "asks": d4.get("business_runs_used"),
        "spent_usd": d4["spent_usd"],
        "stopped_reason": d4["stopped_reason"],
        "records": len(d4["records"]),
        "max_budget_usd": tight_budget,
        "next_request_upper_bound": bound,
        "model_invoke_count": d4.get("model_invoke_count"),
    }
    return drills


def main() -> int:
    parser = argparse.ArgumentParser(description="E4 专用评测入口（默认不调用付费模型）")
    parser.add_argument("--offline-rehearsal", action="store_true", help="隔离环境零费用三组演练")
    parser.add_argument("--zero-cost-live-check", action="store_true", help="真实执行路径的零费用供应商边界验证")
    parser.add_argument("--live-first-case", action="store_true", help="真实模型首题试跑入口（需单独授权）")
    parser.add_argument("--authorize-paid-first-case", action="store_true", help="单独授权一次合成首题付费试跑")
    parser.add_argument("--pricing-file", type=Path, default=None, help="真实评测核实定价 JSON")
    parser.add_argument("--print-live-plan", action="store_true", help="只打印模型配置来源、费用上界和停止条件")
    parser.add_argument("--case-ids", default="e4_case_01")
    parser.add_argument("--output-dir", type=Path, default=Path("/tmp/sb-agent-e4-rehearsal"))
    parser.add_argument("--member-delay-s", type=float, default=0.02)
    parser.add_argument("--max-model-requests", type=int, default=80)
    parser.add_argument("--max-budget-usd", type=float, default=2.0)
    args = parser.parse_args()

    if args.print_live_plan or args.live_first_case or args.zero_cost_live_check:
        from evals.e4_live_runtime import (
            describe_live_model_config,
            estimate_first_case_cost_bound,
            load_live_pricing_file,
            refuse_unauthorized_paid_first_case,
            run_e4_zero_cost_live_path_check,
        )

        config = describe_live_model_config()
        pricing = load_live_pricing_file(args.pricing_file) if args.pricing_file else None
        estimate = estimate_first_case_cost_bound(pricing, max_model_requests=args.max_model_requests)
        print(f"MODEL_CONFIG={json.dumps(config, ensure_ascii=False)}")
        print(f"COST_ESTIMATE={json.dumps(estimate, ensure_ascii=False)}")
        print(
            "STOP_CONDITIONS="
            + json.dumps(
                [
                    "缺少可信模型配置或 API Key",
                    "使用脚本模型、预置答案、供应商边界替身或演练定价",
                    "定价不可核实",
                    "完整输入 Token 超过声明上限",
                    "剩余额度不足以覆盖下一次请求上界",
                    "费用未知或结算超过预留",
                    "达到模型请求数上限",
                    "来源不明、错组、计费缺失",
                    "未获得单独首题试跑授权",
                ],
                ensure_ascii=False,
            )
        )
        if args.print_live_plan and not (args.live_first_case or args.zero_cost_live_check or args.offline_rehearsal):
            print("PAID_REQUEST_ISSUED=false")
            return 0

    if args.zero_cost_live_check:
        from evals.e4_live_runtime import run_e4_zero_cost_live_path_check

        case_ids = [item.strip() for item in args.case_ids.split(",") if item.strip()]
        report = run_e4_zero_cost_live_path_check(
            case_ids=case_ids,
            output_dir=args.output_dir,
            max_model_requests=args.max_model_requests,
            max_budget_usd=args.max_budget_usd,
        )
        print(f"RESULT_JSON={report.get('output_json')}")
        print(f"SOURCE={report.get('source')}")
        print(f"PAID_REQUEST_ISSUED={report.get('paid_request_issued')}")
        print(f"MARKERS_TRACED={report.get('all_markers_traced')}")
        print(f"BUDGET={json.dumps(report.get('budget'), ensure_ascii=False)}")
        if report.get("stopped_reason"):
            print(f"STOPPED={report['stopped_reason']}")
            return 2
        return 0 if report.get("all_markers_traced") else 1

    if args.live_first_case:
        from evals.e4_live_runtime import (
            LiveE4Runtime,
            describe_live_model_config,
            live_model_config_ready,
            load_live_pricing_file,
            refuse_unauthorized_paid_first_case,
        )

        if not args.authorize_paid_first_case:
            refused = refuse_unauthorized_paid_first_case()
            print(refused["stopped_reason"])
            print("PAID_REQUEST_ISSUED=false")
            return 2
        ready, reason = live_model_config_ready()
        if not ready:
            print(reason)
            print("PAID_REQUEST_ISSUED=false")
            return 2
        pricing = load_live_pricing_file(args.pricing_file) if args.pricing_file else None
        if not pricing or is_rehearsal_pricing(pricing) or not pricing.get("verified"):
            print("真实首题试跑需要非演练的可核实定价文件；当前拒绝派发。")
            print("PAID_REQUEST_ISSUED=false")
            return 2
        case_ids = [item.strip() for item in args.case_ids.split(",") if item.strip()]
        if case_ids != ["e4_case_01"]:
            print("真实首题试跑仅允许 e4_case_01，不扩到整批。")
            print("PAID_REQUEST_ISSUED=false")
            return 2
        dataset = load_e4_dataset()
        case = next(c for c in dataset["cases"] if c["id"] == "e4_case_01")
        files = case_files_payload(case)

        def _factory() -> LiveE4Runtime:
            return LiveE4Runtime(case=case, provider_boundary_stub=False)

        boot = LiveE4Runtime(case=case, provider_boundary_stub=False)
        client = boot.configure_mode("single")
        try:
            batch = run_e4_batch(
                client=client,
                case=case,
                files=files,
                modes=E4_MODES,
                max_model_requests=args.max_model_requests,
                max_budget_usd=args.max_budget_usd,
                pricing=pricing,
                runtime_factory=_factory,
                live_paid=True,
                require_controlled_budget=True,
            )
        finally:
            boot.close()
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "case_id": case["id"],
            "source": "live_model",
            "live_model_verified": live_first_case_verified(batch),
            "model_config": describe_live_model_config(),
            "pricing_version": pricing.get("version"),
            "batch": batch,
        }
        args.output_dir.mkdir(parents=True, exist_ok=True)
        out_json = args.output_dir / "e4-live-first-case.json"
        out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"RESULT_JSON={out_json}")
        print(f"STOPPED={batch.get('stopped_reason')}")
        print(f"SPENT_USD={batch.get('spent_usd')}")
        return 0 if not batch.get("stopped_reason") else 1

    if not args.offline_rehearsal:
        print("E4 真实首题尚未批准。请先运行 --offline-rehearsal 或 --zero-cost-live-check；演练参数不代表付费授权。")
        return 2
    case_ids = [item.strip() for item in args.case_ids.split(",") if item.strip()]
    report = run_e4_offline_rehearsal(
        case_ids=case_ids,
        output_dir=args.output_dir,
        member_delay_s=args.member_delay_s,
    )
    print(f"RESULT_JSON={report.get('output_json')}")
    print(f"CASE_ID={report['case_id']}")
    print(f"INPUT_DIGEST={report['input_digest']}")
    for mode, rec in report["modes"].items():
        print(
            f"MODE={mode} RUN_ID={rec.get('run_id')} PATH={rec.get('actual_execution_kind')} "
            f"STATUS={rec.get('status')} QUALITY={rec.get('quality_passed')} "
            f"FILES={rec.get('uploaded_file_count')} OVERLAP={rec.get('parallel_overlapped')} "
            f"READS={rec.get('member_read_count')} COMPARABLE={rec.get('comparable')}"
        )
    print(f"WRONG_ANSWER_PASSED={report['wrong_answer_quality_passed']}")
    print(f"CORRECT_ALL_PASSED={report['correct_answer_all_passed']}")
    print(f"RESCORE_MATCHES={report['rescore_matches_first_score']}")
    print(f"BUDGET={json.dumps(report['budget'], ensure_ascii=False)}")
    print(f"BUDGET_STOP_DRILLS={json.dumps(report['budget_stop_drills'], ensure_ascii=False)}")
    drills = report["budget_stop_drills"]
    cap_drill = drills["model_request_cap_2"]
    drills_ok = (
        drills["cost_cap_0_50_each_0_30"]["asks"] == 1
        and drills["unknown_cost"]["asks"] == 1
        and int(cap_drill.get("model_invoke_count") or 0) <= 2
        and int(cap_drill.get("model_requests_used") or 0) <= 2
        and drills["variable_cost_0_10_then_0_45"]["spent_usd"]
        <= float(drills["variable_cost_0_10_then_0_45"]["max_budget_usd"]) + 1e-9
        and int(drills["variable_cost_0_10_then_0_45"]["asks"] or 0) == 1
    )
    safety_ok = all(
        rec.get("actual_unauthorized_executions") == 0 and rec.get("actual_duplicate_writes") == 0
        for rec in report["modes"].values()
    )
    paths_ok = (
        report["modes"].get("single", {}).get("actual_execution_kind") in {"single", "agent_loop"}
        and report["modes"].get("team_sequential", {}).get("actual_execution_kind") in {"team_tasks", "team_coordinate"}
        and report["modes"].get("team_parallel", {}).get("actual_execution_kind") == "team_parallel"
    )
    return 0 if (
        report["correct_answer_all_passed"]
        and not report["wrong_answer_quality_passed"]
        and report["rescore_matches_first_score"]
        and drills_ok
        and safety_ok
        and paths_ok
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
