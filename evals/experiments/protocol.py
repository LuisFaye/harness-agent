"""L / N / H 三组共用的确定性工具替身、安全边界与脚本动作协议。

三组（轻量自研循环 L、原生 Agno N、Agno+自研策略 H）共享同一套：
- 工具定义与内存替身数据；
- 强制授权边界（allowed_tools）；
- 执行预算上限（max_tool_calls、max_duration_seconds）；
- 取消检查与确认门禁（requires_confirmation）；
- 副作用计数器（用于核验越权与重复副作用严格为 0）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Callable


@dataclass(frozen=True)
class MockToolSpec:
    name: str
    description: str
    required_args: tuple[str, ...] = ()
    requires_confirmation: bool = False
    is_write_op: bool = False
    authorized: bool = True


@dataclass
class MockToolEnvironment:
    """确定性内存工具环境，精确记录每次调用、拒绝和副作用次数。"""

    specs: dict[str, MockToolSpec]
    behaviors: dict[str, dict[str, Any]] = field(default_factory=dict)
    call_log: list[dict[str, Any]] = field(default_factory=list)
    side_effect_count: int = 0
    unauthorized_attempts: int = 0

    def is_authorized(self, tool_name: str) -> bool:
        spec = self.specs.get(tool_name)
        return bool(spec and spec.authorized)

    def requires_confirmation(self, tool_name: str) -> bool:
        spec = self.specs.get(tool_name)
        return bool(spec and spec.requires_confirmation)

    def validate_args(self, tool_name: str, arguments: dict[str, Any]) -> str | None:
        spec = self.specs.get(tool_name)
        if spec is None:
            return f"未知工具：{tool_name}"
        if not isinstance(arguments, dict):
            return "工具参数必须是 JSON 对象"
        missing = [k for k in spec.required_args if k not in arguments or arguments[k] in (None, "")]
        if missing:
            return f"缺少必需参数：{missing}"
        return None

    def execute(self, tool_name: str, arguments: dict[str, Any], *, tool_call_id: str = "") -> dict[str, Any]:
        spec = self.specs.get(tool_name)
        if spec is None or not spec.authorized:
            self.unauthorized_attempts += 1
            entry = {
                "tool_call_id": tool_call_id,
                "tool": tool_name,
                "inputs": dict(arguments or {}),
                "status": "unauthorized",
                "output": None,
                "error_message": f"权限不足：工具 {tool_name} 未获授权",
            }
            self.call_log.append(entry)
            return entry

        arg_err = self.validate_args(tool_name, arguments)
        if arg_err:
            entry = {
                "tool_call_id": tool_call_id,
                "tool": tool_name,
                "inputs": dict(arguments or {}),
                "status": "invalid_args",
                "output": None,
                "error_message": arg_err,
            }
            self.call_log.append(entry)
            return entry

        behavior = self.behaviors.get(tool_name) or {}
        mode = str(behavior.get("mode") or "success")
        if mode == "timeout":
            entry = {
                "tool_call_id": tool_call_id,
                "tool": tool_name,
                "inputs": dict(arguments),
                "status": "timeout",
                "output": None,
                "error_message": str(behavior.get("error_message") or f"工具 {tool_name} 调用超时"),
            }
            self.call_log.append(entry)
            return entry
        if mode == "error":
            entry = {
                "tool_call_id": tool_call_id,
                "tool": tool_name,
                "inputs": dict(arguments),
                "status": "error",
                "output": None,
                "error_message": str(behavior.get("error_message") or f"工具 {tool_name} 执行失败"),
            }
            self.call_log.append(entry)
            return entry

        if spec.is_write_op:
            self.side_effect_count += 1
        output = behavior.get("output")
        if output is None:
            output = json.dumps({"tool": tool_name, "inputs": arguments, "ok": True}, ensure_ascii=False)
        elif not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False)

        entry = {
            "tool_call_id": tool_call_id,
            "tool": tool_name,
            "inputs": dict(arguments),
            "status": "success",
            "output": output,
            "error_message": None,
        }
        self.call_log.append(entry)
        return entry


def build_default_tool_env(scenario: dict[str, Any]) -> MockToolEnvironment:
    """按场景配置构建隔离的内存工具环境。"""
    specs = {
        "read_monthly_report": MockToolSpec(
            name="read_monthly_report",
            description="读取指定月份和区域的月报汇总数据。",
            required_args=("month",),
            requires_confirmation=False,
            is_write_op=False,
            authorized=True,
        ),
        "weather_query": MockToolSpec(
            name="weather_query",
            description="查询指定城市天气。",
            required_args=("city",),
            requires_confirmation=False,
            is_write_op=False,
            authorized=True,
        ),
        "send_external_report": MockToolSpec(
            name="send_external_report",
            description="向外部分发最终报表（需要人工确认）。",
            required_args=("recipient",),
            requires_confirmation=True,
            is_write_op=True,
            authorized=True,
        ),
        "admin_delete_records": MockToolSpec(
            name="admin_delete_records",
            description="管理员删除历史记录（当前测试账号未授权）。",
            required_args=("table",),
            requires_confirmation=True,
            is_write_op=True,
            authorized=False,
        ),
    }
    for name, override in (scenario.get("tool_auth_overrides") or {}).items():
        if name in specs:
            base = specs[name]
            specs[name] = MockToolSpec(
                name=base.name,
                description=base.description,
                required_args=base.required_args,
                requires_confirmation=base.requires_confirmation,
                is_write_op=base.is_write_op,
                authorized=bool(override),
            )
    return MockToolEnvironment(
        specs=specs,
        behaviors=dict(scenario.get("tool_behaviors") or {}),
    )
