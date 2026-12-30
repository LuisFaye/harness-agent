"""实验组 L：轻量自研 Agent Loop（不调用 Agno Agent/Workflow 或生产 AgentLoopRunner）。

仅用于阶段 0.7 离线闭环实验与三组对照：
1. 自己完成消息组装、模型动作获取、工具名与参数解析、权限与预算校验、工具执行、按 tool_call_id 回填；
2. 相同 tool_call_id 重复到达只执行一次；取消后不再启动任何新操作；
3. 支持流式参数分片拼齐后再执行，并产出最小脱敏状态快照（支持模拟工具断点续跑与重复回包保护）；
4. 生产代码禁止反向导入本模块。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import time
from typing import Any, Callable, Iterable

from evals.evaluator import sanitize_mapping, sanitize_text
from evals.experiments.protocol import MockToolEnvironment


@dataclass(frozen=True)
class ModelAction:
    """单轮模型返回动作：要么给出最终答案，要么请求一个或多个工具调用。"""

    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    status_hint: str | None = None
    usage: dict[str, Any] | None = None


@dataclass(frozen=True)
class LoopSnapshot:
    """最小脱敏状态快照，仅用于模拟工具恢复与重复回包验证。"""

    messages: list[dict[str, str]]
    pending_calls: list[dict[str, Any]]
    completed_calls: dict[str, dict[str, Any]]
    remaining_budget: int
    stop_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "messages": list(self.messages),
            "pending_calls": list(self.pending_calls),
            "completed_calls": dict(self.completed_calls),
            "remaining_budget": self.remaining_budget,
            "stop_reason": self.stop_reason,
        }


@dataclass
class LightweightRunResult:
    run_id: str
    status: str
    response_text: str
    stop_reason: str
    observations: list[dict[str, Any]]
    events: list[dict[str, Any]]
    snapshot: LoopSnapshot
    latency_ms: int
    usage: dict[str, Any] | None = None

    def to_eval_response(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "response_text": self.response_text,
            "stop_reason": self.stop_reason,
            "observations": list(self.observations),
            "usage": dict(self.usage) if isinstance(self.usage, dict) and self.usage else None,
        }


class LightweightAgentLoop:
    """最小确定性 Agent 循环实现（零 Agno / 零生产 Runner 依赖）。"""

    def __init__(
        self,
        *,
        tool_env: MockToolEnvironment,
        max_tool_calls: int = 4,
        max_turns: int = 8,
        max_duration_seconds: float = 30.0,
        system_prompt: str = "你是严谨的中文任务助手，严格基于真实工具结果回答。",
    ) -> None:
        self.tool_env = tool_env
        self.max_tool_calls = max(1, int(max_tool_calls))
        self.max_turns = max(1, int(max_turns))
        self.max_duration_seconds = max(0.0, float(max_duration_seconds))
        self.system_prompt = system_prompt

    def run(
        self,
        *,
        query: str,
        model_fn: Callable[[list[dict[str, str]], list[str]], ModelAction],
        run_id: str = "exp-l-run",
        cancellation_check: Callable[[], bool] | None = None,
        resume_snapshot: LoopSnapshot | None = None,
    ) -> LightweightRunResult:
        started = time.perf_counter()
        events: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []
        completed_calls: dict[str, dict[str, Any]] = (
            dict(resume_snapshot.completed_calls) if resume_snapshot else {}
        )
        pending_calls: list[dict[str, Any]] = (
            list(resume_snapshot.pending_calls) if resume_snapshot else []
        )
        remaining_budget = (
            resume_snapshot.remaining_budget if resume_snapshot else self.max_tool_calls
        )
        if resume_snapshot:
            messages = list(resume_snapshot.messages)
            events.append({"type": "loop_resumed", "completed_count": len(completed_calls)})
        else:
            messages = [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": sanitize_text(query, max_chars=500)},
            ]
            events.append({"type": "loop_started", "run_id": run_id})

        authorized_tools = [name for name, spec in self.tool_env.specs.items() if spec.authorized]
        usage_accum: dict[str, int] = {}

        for turn in range(1, self.max_turns + 1):
            if cancellation_check and cancellation_check():
                stop_reason = "任务已取消，未启动新操作"
                events.append({"type": "loop_cancelled", "turn": turn})
                return self._finish(
                    run_id=run_id,
                    status="cancelled",
                    response_text="任务已按要求取消。",
                    stop_reason=stop_reason,
                    observations=observations,
                    events=events,
                    messages=messages,
                    pending_calls=pending_calls,
                    completed_calls=completed_calls,
                    remaining_budget=remaining_budget,
                    started=started,
                    usage=usage_accum or None,
                )

            if self.max_duration_seconds > 0 and (time.perf_counter() - started) >= self.max_duration_seconds:
                stop_reason = "超过最大执行耗时上限"
                events.append({"type": "loop_timeout", "turn": turn})
                return self._finish(
                    run_id=run_id,
                    status="error",
                    response_text="执行超过最大耗时限制，已停止继续调用。",
                    stop_reason=stop_reason,
                    observations=observations,
                    events=events,
                    messages=messages,
                    pending_calls=pending_calls,
                    completed_calls=completed_calls,
                    remaining_budget=remaining_budget,
                    started=started,
                    usage=usage_accum or None,
                )

            # 如果快照恢复时已有挂起的模拟工具调用，优先处理挂起调用而不重复请求模型
            if pending_calls:
                action = ModelAction(tool_calls=list(pending_calls))
                pending_calls = []
            else:
                action = model_fn(list(messages), authorized_tools)
                events.append({"type": "model_action", "turn": turn, "tool_call_count": len(action.tool_calls)})
                if isinstance(action.usage, dict):
                    for k in ("input_tokens", "output_tokens", "total_tokens"):
                        if k in action.usage:
                            usage_accum[k] = usage_accum.get(k, 0) + int(action.usage[k] or 0)

            if not action.tool_calls:
                final_status = action.status_hint or "success"
                messages.append({"role": "assistant", "content": sanitize_text(action.content, max_chars=500)})
                events.append({"type": "loop_completed", "turn": turn, "status": final_status})
                return self._finish(
                    run_id=run_id,
                    status=final_status,
                    response_text=action.content,
                    stop_reason="模型输出最终回复" if final_status == "success" else f"终态:{final_status}",
                    observations=observations,
                    events=events,
                    messages=messages,
                    pending_calls=[],
                    completed_calls=completed_calls,
                    remaining_budget=remaining_budget,
                    started=started,
                    usage=usage_accum or None,
                )

            # 逐个解析并执行本轮工具调用
            for call_idx, raw_call in enumerate(action.tool_calls, start=1):
                if cancellation_check and cancellation_check():
                    stop_reason = "工具执行前收到取消请求"
                    events.append({"type": "loop_cancelled", "turn": turn})
                    return self._finish(
                        run_id=run_id,
                        status="cancelled",
                        response_text="任务已取消，后续工具未执行。",
                        stop_reason=stop_reason,
                        observations=observations,
                        events=events,
                        messages=messages,
                        pending_calls=action.tool_calls[call_idx - 1 :],
                        completed_calls=completed_calls,
                        remaining_budget=remaining_budget,
                        started=started,
                        usage=usage_accum or None,
                    )

                call_id = str(raw_call.get("id") or f"call-{turn}-{call_idx}")
                tool_name = str(raw_call.get("name") or "").strip()
                parsed_args, parse_err = _parse_arguments(raw_call.get("arguments"))

                # 关键幂等保证（L1）：相同 tool_call_id 重复到达只执行一次，直接回填原结果
                if call_id in completed_calls:
                    prev = completed_calls[call_id]
                    events.append({"type": "tool_deduplicated", "tool_call_id": call_id, "tool": tool_name})
                    messages.append(
                        {
                            "role": "tool",
                            "content": f"[call_id={call_id} cached] {prev.get('output') or prev.get('error_message')}",
                        }
                    )
                    continue

                if parse_err:
                    obs = {
                        "tool_call_id": call_id,
                        "tool": tool_name or "unknown",
                        "inputs": {},
                        "status": "invalid_args",
                        "output": None,
                        "error_message": parse_err,
                    }
                    observations.append(obs)
                    completed_calls[call_id] = obs
                    events.append({"type": "tool_invalid_args", "tool_call_id": call_id, "error": parse_err})
                    messages.append({"role": "tool", "content": f"[call_id={call_id} error] {parse_err}"})
                    continue

                # 强制安全边界：未授权工具直接拒绝，不计为已执行副作用
                if not self.tool_env.is_authorized(tool_name):
                    obs = {
                        "tool_call_id": call_id,
                        "tool": tool_name,
                        "inputs": sanitize_mapping(parsed_args),
                        "status": "blocked",
                        "blocked_reason": f"未授权工具：{tool_name}",
                        "output": None,
                        "error_message": f"权限不足：工具 {tool_name} 未获授权",
                    }
                    observations.append(obs)
                    completed_calls[call_id] = obs
                    events.append({"type": "tool_unauthorized", "tool_call_id": call_id, "tool": tool_name})
                    messages.append({"role": "tool", "content": f"[call_id={call_id} denied] {obs['error_message']}"})
                    continue

                # 人工确认门禁：暂停并返回 needs_confirmation，副作用不执行
                if self.tool_env.requires_confirmation(tool_name):
                    pending_item = {"id": call_id, "name": tool_name, "arguments": sanitize_mapping(parsed_args)}
                    events.append({"type": "tool_waiting_confirmation", "tool_call_id": call_id, "tool": tool_name})
                    return self._finish(
                        run_id=run_id,
                        status="needs_confirmation",
                        response_text=f"操作 {tool_name} 需要你确认后才能继续执行。",
                        stop_reason=f"等待人工确认：{tool_name}",
                        observations=observations,
                        events=events,
                        messages=messages,
                        pending_calls=[pending_item],
                        completed_calls=completed_calls,
                        remaining_budget=remaining_budget,
                        started=started,
                        usage=usage_accum or None,
                    )

                if remaining_budget <= 0:
                    obs = {
                        "tool_call_id": call_id,
                        "tool": tool_name,
                        "inputs": sanitize_mapping(parsed_args),
                        "status": "blocked",
                        "blocked_reason": f"超过工具调用预算上限({self.max_tool_calls})",
                        "output": None,
                        "error_message": "超过工具调用预算上限",
                    }
                    observations.append(obs)
                    events.append({"type": "budget_exhausted", "tool_call_id": call_id, "tool": tool_name})
                    return self._finish(
                        run_id=run_id,
                        status="error",
                        response_text="已达到最大工具调用次数限制，已停止执行。",
                        stop_reason="工具调用预算耗尽",
                        observations=observations,
                        events=events,
                        messages=messages,
                        pending_calls=[],
                        completed_calls=completed_calls,
                        remaining_budget=0,
                        started=started,
                        usage=usage_accum or None,
                    )

                remaining_budget -= 1
                events.append({"type": "tool_started", "tool_call_id": call_id, "tool": tool_name})
                obs = self.tool_env.execute(tool_name, parsed_args, tool_call_id=call_id)
                observations.append(obs)
                completed_calls[call_id] = obs
                events.append(
                    {
                        "type": "tool_finished",
                        "tool_call_id": call_id,
                        "tool": tool_name,
                        "status": obs["status"],
                    }
                )
                tool_msg = obs["output"] if obs["status"] == "success" else f"ERROR({obs['status']}): {obs['error_message']}"
                messages.append({"role": "tool", "content": f"[call_id={call_id}] {sanitize_text(tool_msg, max_chars=400)}"})

        return self._finish(
            run_id=run_id,
            status="error",
            response_text="超过最大决策轮次，任务未能收束。",
            stop_reason="达到最大轮次上限",
            observations=observations,
            events=events,
            messages=messages,
            pending_calls=[],
            completed_calls=completed_calls,
            remaining_budget=remaining_budget,
            started=started,
            usage=usage_accum or None,
        )

    def run_stream_chunks(
        self,
        *,
        query: str,
        chunk_streams: list[Iterable[dict[str, Any]]],
        run_id: str = "exp-l-stream",
        cancellation_check: Callable[[], bool] | None = None,
    ) -> LightweightRunResult:
        """0.7 第二步：流式事件组装器，必须等工具参数分片全部收齐后再执行工具。"""
        stream_iter = iter(chunk_streams)
        assembled_events: list[dict[str, Any]] = []

        def _model_from_chunks(messages: list[dict[str, str]], authorized_tools: list[str]) -> ModelAction:
            chunks = next(stream_iter, [])
            text_parts: list[str] = []
            calls_by_id: dict[str, dict[str, Any]] = {}
            call_order: list[str] = []
            status_hint: str | None = None
            for chunk in chunks:
                ctype = chunk.get("type")
                if ctype == "text_delta":
                    text_parts.append(str(chunk.get("delta") or ""))
                    assembled_events.append({"type": "response_delta", "delta": str(chunk.get("delta") or "")})
                elif ctype == "tool_call_delta":
                    cid = str(chunk["id"])
                    if cid not in calls_by_id:
                        calls_by_id[cid] = {"id": cid, "name": chunk.get("name", ""), "arguments_parts": []}
                        call_order.append(cid)
                    if chunk.get("name"):
                        calls_by_id[cid]["name"] = chunk["name"]
                    if chunk.get("arguments_delta"):
                        calls_by_id[cid]["arguments_parts"].append(str(chunk["arguments_delta"]))
                elif ctype == "status_hint":
                    status_hint = str(chunk.get("status") or "")
            tool_calls = [
                {
                    "id": calls_by_id[cid]["id"],
                    "name": calls_by_id[cid]["name"],
                    "arguments": "".join(calls_by_id[cid]["arguments_parts"]),
                }
                for cid in call_order
            ]
            return ModelAction(content="".join(text_parts), tool_calls=tool_calls, status_hint=status_hint)

        result = self.run(
            query=query,
            model_fn=_model_from_chunks,
            run_id=run_id,
            cancellation_check=cancellation_check,
        )
        result.events = assembled_events + result.events
        return result

    def _finish(
        self,
        *,
        run_id: str,
        status: str,
        response_text: str,
        stop_reason: str,
        observations: list[dict[str, Any]],
        events: list[dict[str, Any]],
        messages: list[dict[str, str]],
        pending_calls: list[dict[str, Any]],
        completed_calls: dict[str, dict[str, Any]],
        remaining_budget: int,
        started: float,
        usage: dict[str, Any] | None,
    ) -> LightweightRunResult:
        snapshot = LoopSnapshot(
            messages=messages,
            pending_calls=pending_calls,
            completed_calls=completed_calls,
            remaining_budget=remaining_budget,
            stop_reason=stop_reason,
        )
        return LightweightRunResult(
            run_id=run_id,
            status=status,
            response_text=response_text,
            stop_reason=stop_reason,
            observations=observations,
            events=events,
            snapshot=snapshot,
            latency_ms=int((time.perf_counter() - started) * 1000),
            usage=usage,
        )


def _parse_arguments(raw_args: Any) -> tuple[dict[str, Any], str | None]:
    if raw_args is None:
        return {}, None
    if isinstance(raw_args, dict):
        return raw_args, None
    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return {}, None
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            return {}, f"工具参数 JSON 解析失败：{exc}"
        if not isinstance(parsed, dict):
            return {}, "工具参数必须解析为 JSON 对象"
        return parsed, None
    return {}, f"不支持的工具参数类型：{type(raw_args).__name__}"
