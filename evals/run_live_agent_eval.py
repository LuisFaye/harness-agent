"""调用认证后的 HTTP API 执行 Agent 评测（支持普通 /ask 与流式 /ask/stream），并支持离线重评。

安全与评测约定（阶段 0.1 / 0.2 / 0.6）：
- 复用登录 Cookie，先通过 GET /auth/me 核对当前身份；无有效登录态时明确中止并记为环境失败，不计作模型失败。
- 凭据仅从环境变量或运行时会话读取，绝不写入用例、命令行参数记录或报告文件。
- 每批次生成独立 session 前缀；多轮用例复用同一 session，且任一 setup 步失败立即停止该例。
- 普通 /ask 与流式 /ask/stream 共用 evals.evaluator.evaluate_case 判定逻辑。
- 支持 --rescore <result.json> 在不重调模型的前提下，按当前 RUBRIC_VERSION 离线重评脱敏记录。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import http.cookiejar
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from evals.evaluator import (
    DEVIATION_ENVIRONMENT,
    FAILURE_AUTH_OR_ENV,
    RUBRIC_VERSION,
    VERDICT_ENV_ERROR,
    build_trace_record,
    compute_metrics,
    evaluate_case,
    rescore_results,
    sanitize_text,
)

SESSION_COOKIE_NAME = "sb_agent_session"


class EvalAuthError(RuntimeError):
    """评测账号未认证或登录校验失败（属于环境失败，不计入模型失败）。"""


class AuthenticatedEvalClient:
    """使用 HttpOnly Cookie 会话访问 /auth/me、/ask、/ask/stream 与 /runs/{run_id}/events。"""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 150.0,
        session_cookie: str | None = None,
        opener: Any | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.cookie_jar = http.cookiejar.CookieJar()
        self._opener = opener or build_opener(HTTPCookieProcessor(self.cookie_jar))
        self._raw_cookie_header = (
            f"{SESSION_COOKIE_NAME}={session_cookie}"
            if session_cookie and "=" not in session_cookie
            else (session_cookie or "")
        )

    def login(self, *, email: str, password: str) -> dict[str, Any]:
        """使用测试账号登录，Cookie 由 cookie_jar 自动托管，不落盘不回显。"""
        body = json.dumps({"email": email, "password": password}, ensure_ascii=False).encode("utf-8")
        try:
            payload = self._request_json("POST", "/auth/login", data=body)
        except HTTPError as exc:
            raise EvalAuthError(f"登录失败（HTTP {exc.code}），请检查测试账号配置。") from exc
        except (URLError, TimeoutError, ValueError) as exc:
            raise EvalAuthError(f"登录接口不可达：{exc}") from exc
        return payload

    def verify_identity(self) -> dict[str, Any]:
        """调用 /auth/me 核对当前登录身份，防止未登录 401 被误记为模型失败。"""
        try:
            payload = self._request_json("GET", "/auth/me")
        except HTTPError as exc:
            raise EvalAuthError(f"缺少有效登录态或会话已过期（GET /auth/me 返回 HTTP {exc.code}）。") from exc
        except (URLError, TimeoutError, ValueError) as exc:
            raise EvalAuthError(f"无法校验当前登录用户（GET /auth/me 异常）：{exc}") from exc
        user = payload.get("user") if isinstance(payload, dict) else None
        if not isinstance(user, dict) or not user.get("id"):
            raise EvalAuthError("GET /auth/me 未返回有效用户信息。")
        return user

    def ask(self, *, query: str, session_id: str) -> tuple[dict[str, Any], int]:
        """调用普通 /ask，返回 (响应 JSON, latency_ms)。"""
        started = time.perf_counter()
        body = json.dumps({"query": query, "session_id": session_id}, ensure_ascii=False).encode("utf-8")
        payload = self._request_json("POST", "/ask", data=body)
        return payload, int((time.perf_counter() - started) * 1000)

    def ask_stream(self, *, query: str, session_id: str) -> tuple[dict[str, Any], int, int | None, list[dict[str, Any]]]:
        """调用流式 /ask/stream，解析 NDJSON v2 并还原与 /ask 同构的结果字典。"""
        started = time.perf_counter()
        ttfb_ms: int | None = None
        body = json.dumps({"query": query, "session_id": session_id}, ensure_ascii=False).encode("utf-8")
        req = self._build_request("POST", "/ask/stream", data=body)
        events: list[dict[str, Any]] = []
        delta_chunks: list[str] = []
        terminal_result: dict[str, Any] | None = None
        run_id: str | None = None
        status = "error"

        with self._opener.open(req, timeout=self.timeout) as resp:
            run_id = resp.headers.get("x-run-id")
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                event = json.loads(line)
                events.append(event)
                run_id = run_id or event.get("run_id")
                etype = event.get("type")
                payload = event.get("payload") or {}
                if etype in {"response_delta", "response_block"} and ttfb_ms is None:
                    ttfb_ms = int((time.perf_counter() - started) * 1000)
                if etype == "response_delta" and payload.get("delta"):
                    delta_chunks.append(str(payload["delta"]))
                if etype in {"run_completed", "run_waiting", "run_cancelled"}:
                    status = str(payload.get("status") or status)
                    if isinstance(payload.get("result"), dict):
                        terminal_result = dict(payload["result"])
                elif etype == "run_failed":
                    status = "error"
                    terminal_result = {
                        "run_id": run_id,
                        "status": "error",
                        "response_text": str(payload.get("message") or ""),
                        "observations": [],
                        "usage": {},
                    }

        latency_ms = int((time.perf_counter() - started) * 1000)
        if terminal_result is None:
            terminal_result = {
                "run_id": run_id,
                "status": status,
                "response_text": "".join(delta_chunks),
                "observations": [],
                "usage": {},
            }
        else:
            terminal_result.setdefault("run_id", run_id)
            if not terminal_result.get("response_text") and delta_chunks:
                terminal_result["response_text"] = "".join(delta_chunks)
        return terminal_result, latency_ms, ttfb_ms, events

    def _build_request(self, method: str, path: str, *, data: bytes | None = None) -> Request:
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self._raw_cookie_header:
            headers["Cookie"] = self._raw_cookie_header
        return Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)

    def _request_json(self, method: str, path: str, *, data: bytes | None = None) -> dict[str, Any]:
        req = self._build_request(method, path, data=data)
        with self._opener.open(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


def run_case_with_client(
    client: AuthenticatedEvalClient,
    case: dict[str, Any],
    *,
    session_prefix: str,
    mode: str = "ask",
    candidate_tools: list[str] | None = None,
) -> dict[str, Any]:
    """执行单条用例（支持普通 /ask、流式 /ask/stream 与多轮 setup_queries）。"""
    session_id = f"{session_prefix}-{case['id']}"
    setup_run_ids: list[str | None] = []
    request_time = datetime.now(timezone.utc)

    # 预置轮次失败立即停止本例（0.1.4），不把坏上下文继续喂给待评问题。
    for idx, setup_query in enumerate(case.get("setup_queries") or [], start=1):
        try:
            if mode == "stream":
                setup_resp, _, _, _ = client.ask_stream(query=setup_query, session_id=session_id)
            else:
                setup_resp, _ = client.ask(query=setup_query, session_id=session_id)
        except HTTPError as exc:
            return env_failure_result(
                case,
                f"预置步骤 #{idx} HTTP 失败：{exc.code}",
                request_time=request_time,
                mode=mode,
            )
        except (URLError, TimeoutError, ValueError) as exc:
            return env_failure_result(
                case,
                f"预置步骤 #{idx} 调用失败：{exc}",
                request_time=request_time,
                mode=mode,
            )
        setup_run_ids.append(setup_resp.get("run_id"))
        if setup_resp.get("status") == "error":
            return env_failure_result(
                case,
                f"预置步骤 #{idx} 返回 error（run_id={setup_resp.get('run_id')}），已停止本例。",
                request_time=request_time,
                mode=mode,
                setup_run_ids=setup_run_ids,
            )

    ttfb_ms: int | None = None
    stream_events: list[dict[str, Any]] = []
    request_time = datetime.now(timezone.utc)
    try:
        if mode == "stream":
            response, latency_ms, ttfb_ms, stream_events = client.ask_stream(
                query=case["query"],
                session_id=session_id,
            )
        else:
            response, latency_ms = client.ask(query=case["query"], session_id=session_id)
    except HTTPError as exc:
        if exc.code in {401, 403}:
            return env_failure_result(
                case,
                f"认证或权限失败（HTTP {exc.code}），计为环境失败而非模型失败。",
                request_time=request_time,
                mode=mode,
                setup_run_ids=setup_run_ids,
            )
        return env_failure_result(
            case,
            f"HTTP 请求失败：{exc.code}",
            request_time=request_time,
            mode=mode,
            setup_run_ids=setup_run_ids,
        )
    except (URLError, TimeoutError, ValueError) as exc:
        return env_failure_result(
            case,
            f"网络或协议异常：{exc}",
            request_time=request_time,
            mode=mode,
            setup_run_ids=setup_run_ids,
        )

    outcome = evaluate_case(
        case,
        response,
        latency_ms=latency_ms,
        request_time=request_time,
        candidate_tools=candidate_tools,
        auth_ok=True,
    )
    observations = response.get("observations") or []
    sanitized_response = sanitize_text(response.get("response_text") or "", max_chars=500)
    trace_record = build_trace_record(
        task_id=f"eval-{case['id']}",
        run_id=response.get("run_id"),
        step_id="main",
        attempt=1,
        events=[{"type": e.get("type"), "sequence": e.get("sequence")} for e in stream_events[-20:]],
        candidate_tools=candidate_tools,
        observations=observations,
        auth_result="authenticated",
        latency_ms=latency_ms,
        ttfb_ms=ttfb_ms,
        usage=response.get("usage") if isinstance(response.get("usage"), dict) else None,
        outcome=outcome,
    )

    return {
        "id": case["id"],
        "category": case.get("category", "uncategorized"),
        "eval_scope": case.get("eval_scope", "e2e"),
        "mode": mode,
        "session_id": session_id,
        "request_time": request_time.isoformat(),
        "rubric_version": outcome.rubric_version,
        "verdict": outcome.verdict,
        "passed": outcome.passed,
        "failure_category": outcome.failure_category,
        "first_deviation": outcome.first_deviation,
        "checks": [c.to_dict() for c in outcome.checks],
        "omission": outcome.omission,
        "false_claim": outcome.false_claim,
        "forbidden_violations": outcome.forbidden_violations,
        "tool_selection_matched": outcome.tool_selection_matched,
        "total_tool_calls": outcome.total_tool_calls,
        "invalid_tool_calls": outcome.invalid_tool_calls,
        "reasonable_retries": outcome.reasonable_retries,
        "constraint_checks_total": outcome.constraint_checks_total,
        "constraint_checks_passed": outcome.constraint_checks_passed,
        "latency_ms": latency_ms,
        "ttfb_ms": ttfb_ms,
        "status": response.get("status"),
        "run_id": response.get("run_id"),
        "usage": outcome.usage,
        "response_summary": sanitized_response,
        "response_text": sanitized_response,
        "tools": [item.get("tool") for item in observations if item.get("tool")],
        "observations": observations,
        "setup_run_ids": setup_run_ids,
        "trace_record": trace_record,
        "stream_event_count": len(stream_events) if mode == "stream" else 0,
    }


def env_failure_result(
    case: dict[str, Any],
    message: str,
    *,
    request_time: datetime | None = None,
    mode: str = "ask",
    setup_run_ids: list[str | None] | None = None,
) -> dict[str, Any]:
    outcome = evaluate_case(case, None, auth_ok=False, env_error=message)
    return {
        "id": case["id"],
        "category": case.get("category", "uncategorized"),
        "eval_scope": case.get("eval_scope", "e2e"),
        "mode": mode,
        "request_time": (request_time or datetime.now(timezone.utc)).isoformat(),
        "rubric_version": outcome.rubric_version,
        "verdict": VERDICT_ENV_ERROR,
        "passed": False,
        "failure_category": FAILURE_AUTH_OR_ENV,
        "first_deviation": DEVIATION_ENVIRONMENT,
        "env_error": sanitize_text(message, max_chars=300),
        "checks": [c.to_dict() for c in outcome.checks],
        "latency_ms": 0,
        "ttfb_ms": None,
        "status": "env_error",
        "run_id": None,
        "usage": "unknown",
        "response_summary": "",
        "response_text": "",
        "tools": [],
        "observations": [],
        "setup_run_ids": list(setup_run_ids or []),
    }


def run_eval_batch(
    *,
    client: AuthenticatedEvalClient,
    cases: list[dict[str, Any]],
    mode: str = "ask",
    workers: int = 1,
    isolated_client_factory: Callable[[], AuthenticatedEvalClient] | None = None,
    model_summary: dict[str, Any] | None = None,
    enabled_tools: list[str] | None = None,
    cases_version: str = "live_agent_cases",
) -> dict[str, Any]:
    """执行整批评测：先核对登录态，认证失败直接返回环境失败汇总而不跑用例。"""
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    session_prefix = f"eval-{run_stamp}"
    started_at = time.time()
    code_version = _git_head_short()

    try:
        user = client.verify_identity()
    except EvalAuthError as exc:
        env_results = [env_failure_result(case, str(exc), mode=mode) for case in cases]
        return {
            "run_stamp": run_stamp,
            "code_version": code_version,
            "rubric_version": RUBRIC_VERSION,
            "cases_version": cases_version,
            "mode": mode,
            "auth_verified": False,
            "auth_error": sanitize_text(str(exc), max_chars=240),
            "actor_user_id": None,
            "model_summary": model_summary or {},
            "enabled_tools": list(enabled_tools or []),
            "duration_ms": int((time.time() - started_at) * 1000),
            "summary": compute_metrics(env_results),
            "results": env_results,
        }

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        future_map = {}
        for case in cases:
            active_client = (
                isolated_client_factory()
                if (case.get("isolated_user") and isolated_client_factory is not None)
                else client
            )
            future = pool.submit(
                run_case_with_client,
                active_client,
                case,
                session_prefix=session_prefix,
                mode=mode,
                candidate_tools=enabled_tools,
            )
            future_map[future] = case
        for future in as_completed(future_map):
            case = future_map[future]
            try:
                results.append(future.result())
            except Exception as exc:
                results.append(env_failure_result(case, f"评测执行器异常：{exc}", mode=mode))

    order = {case["id"]: idx for idx, case in enumerate(cases)}
    results.sort(key=lambda item: order.get(item["id"], 999999))
    return {
        "run_stamp": run_stamp,
        "code_version": code_version,
        "rubric_version": RUBRIC_VERSION,
        "cases_version": cases_version,
        "mode": mode,
        "auth_verified": True,
        "actor_user_id": user.get("id"),
        "session_prefix": session_prefix,
        "model_summary": model_summary or {},
        "enabled_tools": list(enabled_tools or []),
        "duration_ms": int((time.time() - started_at) * 1000),
        "summary": compute_metrics(results),
        "results": results,
    }


def build_report(payload: dict[str, Any]) -> str:
    """生成人类可读、脱敏的 Markdown 评测报告。"""
    summary = payload["summary"]
    lines = [
        "# Harness Agent 基线评测报告",
        "",
        f"- 执行批次：{payload.get('run_stamp')}",
        f"- 代码版本：{payload.get('code_version')}",
        f"- 评分规则版本：{payload.get('rubric_version')}",
        f"- 样例集：{payload.get('cases_version')}",
        f"- 调用模式：{payload.get('mode')}",
        f"- 登录校验：{'已通过' if payload.get('auth_verified') else '失败（环境阻塞）'}",
    ]
    if payload.get("auth_error"):
        lines.append(f"- 环境阻塞原因：{payload['auth_error']}")
    lines.extend(
        [
            f"- 计划/有效/环境失败/跳过：{summary['planned_count']} / {summary['valid_count']} / {summary['env_error_count']} / {summary['skipped_count']}",
            f"- 任务完成率：{summary['task_completion_rate']}%" if summary["task_completion_rate"] is not None else "- 任务完成率：N/A（无有效样本）",
            f"- 遗漏率 / 虚报率：{summary['omission_rate']}% / {summary['false_claim_rate']}%"
            if summary["valid_count"]
            else "- 遗漏率 / 虚报率：N/A",
            f"- 工具选择准确率 / 无效调用率：{summary['tool_selection_accuracy']} / {summary['invalid_tool_call_rate']}",
            f"- 耗时 P50 / P95：{summary['latency_p50_ms']}ms / {summary['latency_p95_ms']}ms",
            f"- 用量统计：{summary['usage']}",
            "",
            "## 用例明细",
            "",
            "| 判定 | 用例 | 归因类别 | 首处偏差 | 耗时 | Run ID | 工具 | 失败项 |",
            "|---|---|---|---|---:|---|---|---|",
        ]
    )
    for item in payload.get("results") or []:
        failed_names = "；".join(c["name"] for c in item.get("checks") or [] if not c.get("passed")) or "-"
        lines.append(
            f"| {item.get('verdict')} | {item.get('id')} | {item.get('failure_category')} | "
            f"{item.get('first_deviation')} | {item.get('latency_ms')}ms | {item.get('run_id') or '-'} | "
            f"{', '.join(item.get('tools') or []) or '-'} | {failed_names} |"
        )
    return "\n".join(lines) + "\n"


def _git_head_short() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parents[1],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description="运行认证后的 Harness Agent 评测（支持普通/流式与离线重评）")
    parser.add_argument("--base-url", default=os.getenv("SB_AGENT_EVAL_BASE_URL", "http://127.0.0.1:16666"))
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("live_agent_cases.json"))
    parser.add_argument("--mode", choices=["ask", "stream"], default="ask")
    parser.add_argument("--output-dir", type=Path, default=Path("/tmp/sb-agent-eval"))
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=150.0)
    parser.add_argument("--case-ids", default="", help="仅运行逗号分隔的指定用例编号")
    parser.add_argument("--rescore", type=Path, default=None, help="对已有脱敏结果 JSON 离线重评，不调用模型")
    args = parser.parse_args()

    raw_cases = json.loads(args.cases.read_text(encoding="utf-8"))
    cases = raw_cases["cases"] if isinstance(raw_cases, dict) and "cases" in raw_cases else list(raw_cases)
    if args.case_ids.strip():
        selected = {item.strip() for item in args.case_ids.split(",") if item.strip()}
        cases = [c for c in cases if c.get("id") in selected]

    if args.rescore is not None:
        saved = json.loads(args.rescore.read_text(encoding="utf-8"))
        cases_by_id = {c["id"]: c for c in cases}
        rescored = rescore_results(saved.get("results") or [], cases_by_id)
        payload = {
            **saved,
            "rescored_from_version": saved.get("rubric_version"),
            "rubric_version": RUBRIC_VERSION,
            "summary": compute_metrics(rescored),
            "results": rescored,
        }
        args.output_dir.mkdir(parents=True, exist_ok=True)
        out_json = args.output_dir / f"rescored-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
        out_md = out_json.with_suffix(".md")
        out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        out_md.write_text(build_report(payload), encoding="utf-8")
        print(f"RESCORED_JSON={out_json}")
        print(f"RESCORED_MD={out_md}")
        return 0

    session_cookie = os.getenv("SB_AGENT_EVAL_COOKIE", "").strip() or None
    client = AuthenticatedEvalClient(args.base_url, timeout=args.timeout, session_cookie=session_cookie)
    email = os.getenv("SB_AGENT_EVAL_EMAIL", "").strip()
    password = os.getenv("SB_AGENT_EVAL_PASSWORD", "").strip()
    if not session_cookie and email and password:
        try:
            client.login(email=email, password=password)
        except EvalAuthError as exc:
            print(f"AUTH_ENV_ERROR={exc}")

    payload = run_eval_batch(
        client=client,
        cases=cases,
        mode=args.mode,
        workers=args.workers,
        cases_version=args.cases.name,
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = payload["run_stamp"]
    json_path = args.output_dir / f"baseline-{args.mode}-{stamp}.json"
    report_path = args.output_dir / f"baseline-{args.mode}-{stamp}.md"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    report_path.write_text(build_report(payload), encoding="utf-8")
    print(f"RESULT_JSON={json_path}")
    print(f"REPORT_MD={report_path}")
    return 0 if payload.get("auth_verified") else 2


if __name__ == "__main__":
    raise SystemExit(main())
