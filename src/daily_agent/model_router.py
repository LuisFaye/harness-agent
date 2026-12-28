"""阶段 4.3 模型池、能力路由、故障切换防重与版本化预算核算（D5、D6）。

核心规则：
1. 模型配置拆分连接信息、能力标记（vision/code/planning/summary）、数据范围（data_scope）与版本化费率；
2. 缺价格时如实返回 `"unknown"`，禁止伪造 0 费用；
3. 待确认状态输入“继续”绝不走快答，强制续接原任务；
4. 提交图片时路由到可用视觉模型；若模型池无可用视觉模型则明确提示限制；
5. 主模型超时切备用模型时：
   - 仅允许切至 data_scope 兼容（不扩大数据发送范围）且能力匹配的备用模型；
   - 若已发生外部写操作，必须先核实回执，绝不重放外部副作用；
6. 支持只记录路由决策、不改变实际模型的对照模式（shadow_mode）；
7. 预算接近上限先提示，达到上限时暂停可选操作并保留进度。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ModelPriceRate:
    price_version: str
    currency: str = "USD"
    input_per_1m: float | None = None  # None 表示价格缺失 -> 费用记为 unknown
    output_per_1m: float | None = None


@dataclass(frozen=True)
class ModelPoolEntry:
    model_id: str
    provider: str
    purposes: tuple[str, ...] = ("general",)  # general | planning | summary | vision | code
    supports_vision: bool = False
    data_scope: str = "internal"  # internal | external_public（内部数据禁止切换到 external_public）
    healthy: bool = True
    is_default: bool = False
    price: ModelPriceRate | None = None
    priority: int = 100

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RoutingDecision:
    action: str  # resume_pending_task | route_model | block_no_vision | pause_budget_exceeded | needs_receipt_check
    selected_model_id: str | None
    recommended_model_id: str | None
    reason: str
    shadow_mode: bool = False
    switched_from: str | None = None
    budget_warning: str | None = None
    allow_replay_external_writes: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ModelPoolRouter:
    """支持能力路由、对照模式、安全故障切换与版本化费用估算的模型路由器。"""

    def __init__(self, models: list[ModelPoolEntry]) -> None:
        if not models:
            raise ValueError("模型池至少需要一个默认模型。")
        self.models = list(models)
        self.decision_log: list[dict[str, Any]] = []

    def default_model(self) -> ModelPoolEntry:
        for m in self.models:
            if m.is_default:
                return m
        return self.models[0]

    def route(
        self,
        *,
        query: str,
        purpose: str = "general",
        has_image: bool = False,
        has_pending_confirmation: bool = False,
        has_attachments_or_tools: bool = False,
        required_data_scope: str = "internal",
        shadow_mode: bool = False,
        budget_spent_usd: float = 0.0,
        budget_limit_usd: float | None = None,
        budget_warn_ratio: float = 0.8,
        optional_operation: bool = False,
    ) -> RoutingDecision:
        # 2) 预算检查：接近上限先提示，达到上限时暂停可选操作并保留进度（D5）
        budget_warning: str | None = None
        if budget_limit_usd is not None:
            ratio = budget_spent_usd / budget_limit_usd if budget_limit_usd > 0 else 1.0
            if ratio >= 1.0:
                dec = RoutingDecision(
                    action="pause_budget_exceeded",
                    selected_model_id=None,
                    recommended_model_id=None,
                    reason=f"已达到预算上限（已用 {budget_spent_usd:.4f} / 上限 {budget_limit_usd:.4f}），暂停{'可选' if optional_operation else ''}操作并保留当前进度。",
                    shadow_mode=shadow_mode,
                    budget_warning="budget_exceeded",
                )
                self._log(dec)
                return dec
            if ratio >= budget_warn_ratio:
                budget_warning = f"预算接近上限（已使用 {ratio:.0%}）"

        # 3) 数据范围兼容过滤（内部数据绝不外发到 external_public 模型）
        def scope_compatible(m: ModelPoolEntry) -> bool:
            if required_data_scope == "internal":
                return m.data_scope == "internal"
            return True

        healthy_scoped = [m for m in self.models if m.healthy and scope_compatible(m)]

        if not healthy_scoped:
            dec = RoutingDecision("no_compatible_model", None, None, "没有满足数据范围的健康模型。")
            self._log(dec)
            return dec
        if has_pending_confirmation and not has_image:
            model = next((m for m in healthy_scoped if m.is_default), healthy_scoped[0])
            dec = RoutingDecision("resume_pending_task", model.model_id, model.model_id,
                                  "续接原确认任务。", budget_warning=budget_warning)
            self._log(dec)
            return dec

        # 4) 视觉任务路由：必须选 supports_vision=True，否则明确提示限制（D5）
        if has_image or purpose == "vision":
            vision_candidates = sorted(
                [m for m in healthy_scoped if m.supports_vision],
                key=lambda m: (m.priority, m.model_id),
            )
            if not vision_candidates:
                dec = RoutingDecision(
                    action="block_no_vision",
                    selected_model_id=None,
                    recommended_model_id=None,
                    reason="当前数据范围内没有可用的视觉模型，无法直接解析图片，请配置视觉模型或改用文字描述。",
                    shadow_mode=shadow_mode,
                    budget_warning=budget_warning,
                )
                self._log(dec)
                return dec
            rec_model = vision_candidates[0]
            actual = self.default_model() if shadow_mode else rec_model
            dec = RoutingDecision(
                action="route_model",
                selected_model_id=actual.model_id,
                recommended_model_id=rec_model.model_id,
                reason=f"包含图片输入，路由至视觉模型 {rec_model.model_id}" + ("（对照模式保持默认模型）" if shadow_mode else ""),
                shadow_mode=shadow_mode,
                budget_warning=budget_warning,
            )
            self._log(dec)
            return dec

        # 5) 常规用途路由（仅无附件/无工具依赖且为普通问答时可选轻量快答模型）
        effective_purpose = purpose
        if effective_purpose == "fast" and has_attachments_or_tools:
            effective_purpose = "general"

        matched = sorted(
            [m for m in healthy_scoped if effective_purpose in m.purposes],
            key=lambda m: (m.priority, m.model_id),
        )
        rec_model = matched[0] if matched else (healthy_scoped[0] if healthy_scoped else self.default_model())
        actual = self.default_model() if shadow_mode else rec_model
        dec = RoutingDecision(
            action="route_model",
            selected_model_id=actual.model_id,
            recommended_model_id=rec_model.model_id,
            reason=f"按用途 {effective_purpose} 选择模型 {rec_model.model_id}" + ("（对照模式未实际切换）" if shadow_mode else ""),
            shadow_mode=shadow_mode,
            budget_warning=budget_warning,
        )
        self._log(dec)
        return dec

    def select_fallback_on_timeout(
        self,
        *,
        failed_model_id: str,
        purpose: str = "general",
        has_image: bool = False,
        required_data_scope: str = "internal",
        external_write_occurred: bool = False,
        receipt_verified: bool = True,
    ) -> RoutingDecision:
        """主模型超时故障切换：不扩大数据范围；已发生外部写操作必须先核实回执且禁止重放（D5）。"""
        if external_write_occurred and not receipt_verified:
            dec = RoutingDecision(
                action="needs_receipt_check",
                selected_model_id=None,
                recommended_model_id=None,
                reason="主模型超时前已触发外部写操作且回执未核实，禁止直接切备用模型重放整段操作。",
                switched_from=failed_model_id,
                allow_replay_external_writes=False,
            )
            self._log(dec)
            return dec

        def ok(m: ModelPoolEntry) -> bool:
            if m.model_id == failed_model_id or not m.healthy:
                return False
            if required_data_scope == "internal" and m.data_scope != "internal":
                return False
            if has_image and not m.supports_vision:
                return False
            return True

        candidates = sorted([m for m in self.models if ok(m)], key=lambda m: (0 if purpose in m.purposes else 1, m.priority))
        if not candidates:
            dec = RoutingDecision(
                action="block_no_vision" if has_image else "needs_receipt_check",
                selected_model_id=None,
                recommended_model_id=None,
                reason="无满足数据范围与能力约束的可用备用模型，停止切换。",
                switched_from=failed_model_id,
                allow_replay_external_writes=False,
            )
            self._log(dec)
            return dec

        chosen = candidates[0]
        dec = RoutingDecision(
            action="route_model",
            selected_model_id=chosen.model_id,
            recommended_model_id=chosen.model_id,
            reason=f"主模型 {failed_model_id} 超时，安全切换至同数据范围备用模型 {chosen.model_id}（不重放已提交外部写操作）。",
            switched_from=failed_model_id,
            allow_replay_external_writes=False,
        )
        self._log(dec)
        return dec

    def estimate_usage_cost(
        self,
        *,
        model_id: str,
        provider_input_tokens: int | None,
        provider_output_tokens: int | None,
        local_estimated_input_tokens: int = 0,
        local_estimated_output_tokens: int = 0,
    ) -> dict[str, Any]:
        """供应方实际用量与本地估计分列；价格缺失时明确显示 unknown（D5）。"""
        entry = next((m for m in self.models if m.model_id == model_id), None)
        in_toks = provider_input_tokens if provider_input_tokens is not None else local_estimated_input_tokens
        out_toks = provider_output_tokens if provider_output_tokens is not None else local_estimated_output_tokens

        cost: float | str = "unknown"
        currency = "unknown"
        price_version = "missing"
        if entry and entry.price and entry.price.input_per_1m is not None and entry.price.output_per_1m is not None:
            cost = round(
                (in_toks / 1_000_000.0) * entry.price.input_per_1m
                + (out_toks / 1_000_000.0) * entry.price.output_per_1m,
                6,
            )
            currency = entry.price.currency
            price_version = entry.price.price_version

        return {
            "model_id": model_id,
            "provider_usage": {
                "input_tokens": provider_input_tokens,
                "output_tokens": provider_output_tokens,
            },
            "local_estimated_usage": {
                "input_tokens": local_estimated_input_tokens,
                "output_tokens": local_estimated_output_tokens,
            },
            "estimated_cost": cost,
            "currency": currency,
            "price_version": price_version,
        }

    def _log(self, decision: RoutingDecision) -> None:
        self.decision_log.append(decision.to_dict())
