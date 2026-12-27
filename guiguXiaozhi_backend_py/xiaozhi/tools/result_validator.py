"""B7 工具结果契约与重试策略解释 —— 纯函数，无 I/O。

方案 §3.1 / §3.2：
  * ``result_schema`` 在工具返回后统一做结构校验；错误结果仍由 ``ToolResult``
    稳定结构承载（``success`` / ``error_type`` / ``content`` / ``metadata``）；
  * ``retry_policy`` 由执行层统一解释，不允许「模型再调一次」冒充对账：
    ``never``              禁止自动重试；
    ``safe_idempotent``    仅只读工具在确定失败时可安全重试；
    ``query_before_retry`` 写操作必须先查业务事实/对账仍不确定则保持 UNKNOWN，
                           绝不直接重放写 Adapter。

现实约束：四个真实业务工具返回的是面向患者的中文文本（非 JSON），
因此 ``result_schema`` 只在返回内容可解析为 JSON 时做结构校验；
非 JSON 文本视为「非结构化消息」，不制造误报。JSON 顶层非 object 或
声明字段类型不符则判为结构违规。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from xiaozhi.core.tool import ToolDefinition, ToolResult

_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def validate_result_schema(
    result: ToolResult, definition: ToolDefinition
) -> Optional[str]:
    """返回结构违规原因；合规或非 JSON 文本返回 None。"""
    schema = definition.result_schema or {}
    if not schema or not result.success:
        return None
    text = str(result.content or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None  # 非结构化中文消息，不按 JSON 契约误判
    if not isinstance(parsed, dict):
        return f"工具 {definition.name} 返回的 JSON 顶层必须为 object"
    for name, spec in (schema.get("properties") or {}).items():
        if name not in parsed or not isinstance(spec, dict):
            continue
        expected = spec.get("type")
        check = _TYPE_CHECKS.get(expected)
        if check and not check(parsed[name]):
            return (
                f"工具 {definition.name} 结果字段 {name} 类型应为 {expected}，"
                f"收到 {type(parsed[name]).__name__}"
            )
    for required in schema.get("required") or ():
        if required not in parsed:
            return f"工具 {definition.name} 结果缺少必填字段 {required}"
    return None


def retry_decision(definition: ToolDefinition, result: ToolResult) -> str:
    """解释本次结果是否允许自动重试（只做判定，不执行重试）。

    返回 ``never`` / ``retry_safe`` / ``reconcile_before_retry``。
    """
    meta: Dict[str, Any] = result.metadata or {}
    is_unknown = meta.get("authoritative_status") == "UNKNOWN"
    is_timeout = result.error_type == "ToolTimeout"
    if definition.is_write:
        # 写操作结果未知 / 超时 → 必须查业务事实对账，禁止重放 Adapter
        if is_unknown or is_timeout or definition.retry_policy == "query_before_retry":
            return "reconcile_before_retry"
        return "never"
    if definition.retry_policy == "safe_idempotent" and not result.success and not is_timeout:
        return "retry_safe"
    return "never"
