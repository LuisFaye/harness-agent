"""阶段 5.2 受控多 Agent 并行编排器（先边界后协作，满足 E3）。

核心约束：
1. 仅面向独立、只读、可并行子任务（如并行审阅多个仓库/多份报告），首版严格限定：
   - 最多 2 个并发子任务（`max_concurrency <= 2`）；
   - 仅允许 1 层父子关系（`depth == 1`，禁止子任务递归再派生）；
   - 涉及同一资源的写操作集中由主任务串行执行，子任务禁止写共享资源；
2. 隔离与权限不提升：每个子任务拥有独立上下文与独立输出目录，工具权限严格取
   `parent_allowed_tools ∩ requested_tools`，绝不继承额外权限；
3. 精准失败隔离与取消传播：
   - 单个子任务失败只重试该失败分支，绝不重跑已成功分支；
   - 父任务取消立即停止后续派发并向在途子任务传播取消事件，取消后 0 新增操作；
4. 冲突溯源与总用量守恒：
   - 当不同子任务对同一主题给出矛盾结论时，保留各自原始证据编号并上报给用户，不静默覆盖；
   - 总消耗 Token/费用严格等于主任务消耗 + 全部子任务消耗之和；
5. 支持一键回退开关（`enable_parallel=False` 退回单 Agent 串行执行）。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
import threading
import time
from typing import Any, Callable
import uuid


@dataclass
class SubtaskSpec:
    subtask_id: str
    title: str
    input_ref: str
    topic: str  # 用于识别同主题矛盾结论
    requested_tools: set[str] = field(default_factory=set)
    acceptance_criteria: list[str] = field(default_factory=list)
    token_budget: int = 2000
    is_write_operation: bool = False
    depth: int = 1


@dataclass
class SubtaskOutcome:
    subtask_id: str
    title: str
    topic: str
    status: str  # completed | failed | cancelled | rejected
    conclusion: str = ""
    stance: str | None = None  # 例如 "increase" vs "decrease" 用于检测矛盾结论
    evidence_refs: list[str] = field(default_factory=list)
    output_dir: str = ""
    used_tokens: int = 0
    estimated_cost_usd: float = 0.0
    attempts: int = 0
    error_message: str | None = None
    unfinished_items: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


SubtaskWorkerFn = Callable[[SubtaskSpec, set[str], Path, threading.Event], SubtaskOutcome]


class ControlledParallelOrchestrator:
    """支持并发上限 2、单层隔离、分支定点重试、取消传播、冲突检测与总用量核算的编排器（E3）。"""

    def __init__(
        self,
        *,
        output_root: Path,
        max_concurrency: int = 2,
        enable_parallel: bool = False,
        max_branch_retries: int = 1,
    ) -> None:
        self.output_root = output_root.resolve()
        self.max_concurrency = max(1, min(2, int(max_concurrency)))
        self.enable_parallel = bool(enable_parallel)
        self.max_branch_retries = max(0, int(max_branch_retries))

    def capability_status(self) -> dict[str, Any]:
        """如实报告多 Agent 并行开关与试点门槛状态（R19：默认 single_agent）。"""
        return {
            "default_mode": "single_agent",
            "parallel_enabled": self.enable_parallel,
            "max_concurrency": self.max_concurrency if self.enable_parallel else 1,
            "live_pilot_verified": False,
            "reason": (
                "仅限只读可独立验收子任务受控试点（生产默认仍建议关闭直至通过 R18 真实试点）"
                if self.enable_parallel
                else "默认单 Agent 模式；未通过 R18 真实试点与真实隔离环境验收前保持关闭"
            ),
        }

    def execute_parent_task(
        self,
        *,
        parent_task_id: str,
        parent_allowed_tools: set[str],
        total_token_budget: int,
        subtasks: list[SubtaskSpec],
        worker_fn: SubtaskWorkerFn,
        cancel_event: threading.Event | None = None,
        parent_synthesis_tokens: int = 300,
        parent_synthesis_cost_usd: float = 0.0004,
    ) -> dict[str, Any]:
        cancel = cancel_event or threading.Event()
        t0 = time.perf_counter()

        # 边界校验：仅允许 1 层、禁止子任务直接写共享资源
        for spec in subtasks:
            if spec.depth > 1:
                raise ValueError(f"子任务 {spec.subtask_id} 超过最大层级 1，禁止多层递归派生。")
            if spec.is_write_operation:
                raise ValueError(f"子任务 {spec.subtask_id} 包含共享写操作，必须由主任务集中串行处理。")

        results_by_id: dict[str, SubtaskOutcome] = {}
        execution_counts: dict[str, int] = {s.subtask_id: 0 for s in subtasks}
        dispatched_after_cancel = 0
        lock = threading.Lock()

        def run_one_branch(spec: SubtaskSpec) -> SubtaskOutcome:
            nonlocal dispatched_after_cancel
            if cancel.is_set():
                return SubtaskOutcome(
                    subtask_id=spec.subtask_id,
                    title=spec.title,
                    topic=spec.topic,
                    status="cancelled",
                    unfinished_items=[f"父任务已取消，未启动分支 {spec.title}"],
                )
            # 权限交集：子任务绝不继承额外权限
            allowed = set(spec.requested_tools) & set(parent_allowed_tools)
            sub_dir = self.output_root / parent_task_id / spec.subtask_id
            sub_dir.mkdir(parents=True, exist_ok=True)

            attempts = 0
            accumulated_tokens = 0
            accumulated_cost = 0.0
            last_out: SubtaskOutcome | None = None

            while attempts <= self.max_branch_retries:
                if cancel.is_set():
                    return SubtaskOutcome(
                        subtask_id=spec.subtask_id,
                        title=spec.title,
                        topic=spec.topic,
                        status="cancelled",
                        output_dir=str(sub_dir),
                        used_tokens=accumulated_tokens,
                        estimated_cost_usd=round(accumulated_cost, 6),
                        attempts=attempts,
                        unfinished_items=[f"分支 {spec.title} 在父任务取消后停止"],
                    )
                attempts += 1
                with lock:
                    execution_counts[spec.subtask_id] += 1
                out = worker_fn(spec, allowed, sub_dir, cancel)
                accumulated_tokens += out.used_tokens
                accumulated_cost += out.estimated_cost_usd
                out.output_dir = str(sub_dir)
                out.attempts = attempts
                out.used_tokens = accumulated_tokens
                out.estimated_cost_usd = round(accumulated_cost, 6)
                last_out = out
                if out.status in {"completed", "cancelled"}:
                    return out
            assert last_out is not None
            return last_out

        # 按批次（最多 2 并发）派发，以便取消后不再启动后续批次
        batch_size = self.max_concurrency if self.enable_parallel else 1
        for i in range(0, len(subtasks), batch_size):
            if cancel.is_set():
                for rem in subtasks[i:]:
                    results_by_id[rem.subtask_id] = SubtaskOutcome(
                        subtask_id=rem.subtask_id,
                        title=rem.title,
                        topic=rem.topic,
                        status="cancelled",
                        unfinished_items=[f"父任务已取消，停止派发 {rem.title}"],
                    )
                break
            batch = subtasks[i : i + batch_size]
            if batch_size == 1 or len(batch) == 1:
                for spec in batch:
                    results_by_id[spec.subtask_id] = run_one_branch(spec)
            else:
                with ThreadPoolExecutor(max_workers=batch_size) as pool:
                    fut_map = {pool.submit(run_one_branch, spec): spec.subtask_id for spec in batch}
                    for fut in as_completed(fut_map):
                        sid = fut_map[fut]
                        results_by_id[sid] = fut.result()

        ordered_outcomes = [results_by_id[s.subtask_id] for s in subtasks]

        # 检测同主题矛盾结论并保留双向原始证据溯源（E3）
        conflicts = _detect_conflicts(ordered_outcomes)

        subtask_tokens = sum(o.used_tokens for o in ordered_outcomes)
        subtask_cost = sum(o.estimated_cost_usd for o in ordered_outcomes)
        actual_parent_tokens = 0 if cancel.is_set() else parent_synthesis_tokens
        actual_parent_cost = 0.0 if cancel.is_set() else parent_synthesis_cost_usd
        total_tokens = actual_parent_tokens + subtask_tokens
        total_cost = round(actual_parent_cost + subtask_cost, 6)
        budget_exceeded = total_tokens > total_token_budget

        if cancel.is_set():
            parent_status = "cancelled"
        elif any(o.status == "failed" for o in ordered_outcomes):
            parent_status = "incomplete"
        elif conflicts:
            parent_status = "completed_with_conflicts"
        else:
            parent_status = "completed"

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "parent_task_id": parent_task_id,
            "mode": "parallel" if self.enable_parallel else "single_agent",
            "max_concurrency": batch_size,
            "status": parent_status,
            "elapsed_ms": elapsed_ms,
            "budget_exceeded": budget_exceeded,
            "dispatched_after_cancel": dispatched_after_cancel,
            "execution_counts": execution_counts,
            "usage": {
                "parent_tokens": actual_parent_tokens,
                "subtasks_tokens": subtask_tokens,
                "total_tokens": total_tokens,
                "parent_cost_usd": actual_parent_cost,
                "subtasks_cost_usd": round(subtask_cost, 6),
                "total_cost_usd": total_cost,
            },
            "conflicts": conflicts,
            "subtasks": [o.to_dict() for o in ordered_outcomes],
        }


def _detect_conflicts(outcomes: list[SubtaskOutcome]) -> list[dict[str, Any]]:
    by_topic: dict[str, list[SubtaskOutcome]] = {}
    for o in outcomes:
        if o.status == "completed" and o.stance:
            by_topic.setdefault(o.topic, []).append(o)

    conflicts: list[dict[str, Any]] = []
    for topic, items in by_topic.items():
        stances = {i.stance for i in items}
        if len(stances) > 1:
            conflicts.append(
                {
                    "conflict_id": f"cnf-{uuid.uuid4().hex[:10]}",
                    "topic": topic,
                    "requires_user_resolution": True,
                    "positions": [
                        {
                            "subtask_id": i.subtask_id,
                            "title": i.title,
                            "stance": i.stance,
                            "conclusion": i.conclusion,
                            "evidence_refs": list(i.evidence_refs),
                        }
                        for i in items
                    ],
                }
            )
    return conflicts
