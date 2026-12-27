"""B7 护栏：SecureToolExecutor 的超时 / UNKNOWN / 逐工具 scope / 结果契约 / 重试解释。

对齐《主体Agent生产化架构最终整改方案》§3.2 固定执行流水线：
    Normalize → Preflight Policy / Required Scopes → Deterministic Prevalidation
    → Approval Gate → Schema + Generic Validation → Injection Guard
    → Persist STARTED → Execute Adapter → Persist Outcome + Audit + Result Validation
    → ToolResult back to Loop

本批钉死的红线：
  1. ``ToolDefinition.timeout_seconds`` 由执行器强制执行，写工具超时必须转成
     ``authoritative_status=UNKNOWN`` + 固定文案，只读超时是确定失败；
  2. ``permissions_required`` 逐项校验，认证关闭时沿用一期行为；
  3. ``_validate_generic`` 尊重 JSON Schema 类型，不再把一切参数当字符串；
  4. ``result_schema`` 仅对成功且可解析为 JSON 的结果生效，写违规转 UNKNOWN、
     只读违规确定失败，中文非结构化文本不误报；
  5. ``retry_decision`` 只解释不执行写 Adapter 重放；
  6. ``CancelledError`` 原样透传给 ToolCoordinator 的取消收口，span 留痕完整。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from xiaozhi.core.message import ToolCall as LoopToolCall  # noqa: E402
from xiaozhi.core.tool import (  # noqa: E402
    RiskLevel,
    Tool,
    ToolDefinition,
    ToolParameter,
    ToolResult,
)
from xiaozhi.models.ollama import ChatTurn  # noqa: E402
from xiaozhi.ops.metrics import MetricsCollector  # noqa: E402
from xiaozhi.reliability.tracing import (  # noqa: E402
    register_span_sink,
    unregister_span_sink,
)
from xiaozhi.runtime.engine import AgentEngine, AgentEngineResultHolder  # noqa: E402
from xiaozhi.runtime.response_gate import UNKNOWN_NOTICE  # noqa: E402
from xiaozhi.runtime.state import TurnState  # noqa: E402
from xiaozhi.runtime.tool_coordinator import ToolCoordinator  # noqa: E402
from xiaozhi.security.approval_service import (  # noqa: E402
    ApprovalContext,
    reset_approval_context,
    set_approval_context,
)
from xiaozhi.security.permissions import PermissionDecisionEngine, PermissionLevel  # noqa: E402
from xiaozhi.security.principal import (  # noqa: E402
    APPOINTMENT_WRITE_SCOPE,
    DEFAULT_SCOPES,
    Principal,
)
from xiaozhi.security.secure_executor import SecureToolExecutor, ToolCall  # noqa: E402
from xiaozhi.tools.result_validator import retry_decision, validate_result_schema  # noqa: E402


# ---------------------------------------------------------------- 测试夹具


class ScriptedTool(Tool):
    """按脚本返回/阻塞/抛取消的工具，定义完全由测试给定。"""

    def __init__(
        self,
        definition: ToolDefinition,
        handler=None,
    ) -> None:
        self._definition = definition
        self._handler = handler
        self.received: Optional[Dict[str, Any]] = None
        self.call_count = 0

    def definition(self) -> ToolDefinition:
        return self._definition

    async def call(self, params: Dict[str, Any]) -> ToolResult:
        self.call_count += 1
        self.received = dict(params)
        if self._handler is not None:
            return await self._handler(dict(params))
        return ToolResult.ok("OK")


def _read_definition(**kwargs) -> ToolDefinition:
    base = dict(
        name="查询是否有号源",
        description="查询号源",
        parameters=[ToolParameter("dept", "string", "科室")],
        risk_level=RiskLevel.READ_ONLY,
        timeout_seconds=1,
    )
    base.update(kwargs)
    return ToolDefinition(**base)


def _write_definition(**kwargs) -> ToolDefinition:
    base = dict(
        name="预约挂号",
        description="预约挂号",
        parameters=[ToolParameter("dept", "string", "科室")],
        risk_level=RiskLevel.WRITE,
        permissions_required=[APPOINTMENT_WRITE_SCOPE],
        idempotency_required=True,
        retry_policy="query_before_retry",
        timeout_seconds=1,
    )
    base.update(kwargs)
    return ToolDefinition(**base)


def _executor(tool: Tool, metrics: Optional[MetricsCollector] = None) -> SecureToolExecutor:
    engine = PermissionDecisionEngine(policies={tool.definition().name: PermissionLevel.AUTO})
    return SecureToolExecutor(engine, no_ui_policy="deny", metrics=metrics)


def _counter(metrics: MetricsCollector, name: str) -> float:
    return metrics.snapshot()["counters"].get(name, 0.0)


async def _run(
    tool: Tool,
    args: Optional[Dict[str, Any]] = None,
    *,
    metrics: Optional[MetricsCollector] = None,
    auth_enabled: bool = False,
    scopes=None,
) -> ToolResult:
    set_approval_context(
        ApprovalContext(
            principal=Principal(
                subject_id="alice",
                scopes=frozenset(DEFAULT_SCOPES if scopes is None else scopes),
            ),
            auth_enabled=auth_enabled,
        )
    )
    try:
        executor = _executor(tool, metrics=metrics)
        return await executor.execute(
            ToolCall(tool_name=tool.definition().name, args=dict(args or {"dept": "呼吸内科"})),
            tool,
        )
    finally:
        reset_approval_context()


def _never_finish(_params):
    # 永不主动结束，由 SecureToolExecutor 的 wait_for 掐断
    return asyncio.Event().wait()


# ---------------------------------------------------------------- 1. 超时与 UNKNOWN


async def test_write_tool_timeout_becomes_unknown_with_fixed_notice():
    """写工具超时 → ToolTimeout + UNKNOWN + 固定文案 + 对账优先重试决策。"""
    metrics = MetricsCollector()
    tool = ScriptedTool(_write_definition(timeout_seconds=0.01), _never_finish)

    result = await _run(tool, metrics=metrics)

    assert not result.success
    assert result.error_type == "ToolTimeout"
    assert result.content == UNKNOWN_NOTICE
    assert result.metadata["authoritative_status"] == "UNKNOWN"
    assert result.metadata["timeout_seconds"] == 0.01
    assert result.metadata["retry_decision"] == "reconcile_before_retry"
    assert result.execution_time == pytest.approx(0.01, abs=0.005)
    assert _counter(metrics, "tool_timeout_total") == 1
    assert tool.call_count == 1


async def test_read_only_tool_timeout_is_definite_failure_without_unknown():
    """只读超时是确定失败，绝不制造 phantom UNKNOWN。"""
    metrics = MetricsCollector()
    tool = ScriptedTool(_read_definition(timeout_seconds=0.01), _never_finish)

    result = await _run(tool, metrics=metrics)

    assert not result.success
    assert result.error_type == "ToolTimeout"
    assert "查询超时" in result.content
    assert "authoritative_status" not in result.metadata
    assert result.metadata["retry_decision"] == "never"
    assert _counter(metrics, "tool_timeout_total") == 1


async def test_cancelled_error_propagates_to_cancellation_settlement():
    """外部取消不被异常兜底吞掉，交给上层 settle_cancelled_tool 收口。"""

    async def _cancel(_params):
        raise asyncio.CancelledError()

    tool = ScriptedTool(_write_definition(), _cancel)
    with pytest.raises(asyncio.CancelledError):
        await _run(tool)


# ---------------------------------------------------------------- 2. 逐工具 scope


async def test_missing_tool_scope_denies_before_adapter():
    """逐工具 permissions_required 缺失 → 拒绝，工具一次都不执行。"""
    metrics = MetricsCollector()
    tool = ScriptedTool(_write_definition(permissions_required=["appointment:write", "ops:read"]))

    result = await _run(tool, metrics=metrics, auth_enabled=True, scopes=frozenset(DEFAULT_SCOPES))

    assert not result.success
    assert result.error_type == "ApprovalRejected"
    assert result.metadata["approval"]["reason_code"] == "missing_tool_scope"
    assert "ops:read" in result.content
    assert tool.call_count == 0
    assert _counter(metrics, "tool_scope_denied_total") == 1


async def test_auth_disabled_skips_per_tool_scope_check():
    """认证关闭时无 Principal 可判定，沿用一期行为。"""
    tool = ScriptedTool(_write_definition(permissions_required=["appointment:write"]))

    result = await _run(tool, auth_enabled=False, scopes=frozenset())

    assert result.success
    assert tool.call_count == 1


async def test_all_required_scopes_pass_preflight():
    """逐项具备所需 scope 时放行（后续写操作仍需审批闭环）。"""
    metrics = MetricsCollector()
    tool = ScriptedTool(
        _write_definition(permissions_required=[APPOINTMENT_WRITE_SCOPE]),
        lambda _params: asyncio.sleep(0, result=ToolResult.ok("预约成功")),
    )

    result = await _run(tool, metrics=metrics, auth_enabled=True)

    assert result.success
    assert _counter(metrics, "tool_scope_denied_total") == 0


# ---------------------------------------------------------------- 3. 参数类型尊重 schema


async def test_validate_generic_respects_non_string_schema_types():
    """B7：integer / number / boolean / array / object 入参不再被误判为字符串。"""

    async def _handler(params):
        return ToolResult.ok(str(params))

    definition = ToolDefinition(
        name="结构化查询",
        description="结构化查询",
        parameters=[
            ToolParameter("count", "integer", "数量"),
            ToolParameter("ratio", "number", "比例"),
            ToolParameter("enabled", "boolean", "开关"),
            ToolParameter("items", "array", "列表"),
            ToolParameter("filter", "object", "条件"),
        ],
        risk_level=RiskLevel.READ_ONLY,
    )
    tool = ScriptedTool(definition, _handler)
    args = {
        "count": 3,
        "ratio": 0.75,
        "enabled": True,
        "items": ["a", "b"],
        "filter": {"dept": "呼吸内科"},
    }

    result = await _run(tool, args=args)

    assert result.success, result.content
    assert tool.received == args


async def test_validate_generic_still_rejects_long_string():
    """字符串 512 字符上限依旧生效。"""
    tool = ScriptedTool(_read_definition())

    result = await _run(tool, args={"dept": "科" * 513})

    assert not result.success
    assert result.error_type == "ValidationError"
    assert tool.call_count == 0


def test_validate_generic_rejects_non_string_for_string_schema():
    """通用体检本身：声明为 string 的参数收到非字符串仍拒绝。"""
    definition = _read_definition()
    reason = SecureToolExecutor._validate_generic(
        ToolCall(tool_name=definition.name, args={"dept": 123}), definition
    )
    assert reason and "必须是字符串" in reason


async def test_schema_aware_coercion_preserves_string_healing():
    """string 参数仍保留 20261111 → '20261111' 的小模型自愈能力。"""
    tool = ScriptedTool(_read_definition())

    result = await _run(tool, args={"dept": 20261111})

    assert result.success
    assert tool.received == {"dept": "20261111"}


# ---------------------------------------------------------------- 4. 结果契约与重试解释


async def test_write_result_schema_violation_becomes_unknown():
    """写工具返回 JSON 结构违规 → 不宣称失败/回滚，转 UNKNOWN 待核实。"""
    metrics = MetricsCollector()
    tool = ScriptedTool(
        _write_definition(
            result_schema={
                "type": "object",
                "properties": {"booking_id": {"type": "string"}},
                "required": ["booking_id"],
            }
        ),
        lambda _params: asyncio.sleep(0, result=ToolResult.ok('{"booking_id": 123}')),
    )

    result = await _run(tool, metrics=metrics)

    assert result.success  # Adapter 本身成功，副作用可能已提交
    assert result.metadata["result_schema_violation"]
    assert result.metadata["authoritative_status"] == "UNKNOWN"
    assert result.metadata["retry_decision"] == "reconcile_before_retry"
    assert _counter(metrics, "tool_result_schema_violation_total") == 1


async def test_read_result_schema_violation_is_definite_failure():
    """只读工具返回 JSON 结构违规 → 确定失败 ResultSchemaViolation。"""
    metrics = MetricsCollector()
    tool = ScriptedTool(
        _read_definition(
            result_schema={"type": "object", "required": ["slots"]},
        ),
        lambda _params: asyncio.sleep(0, result=ToolResult.ok('{"empty": true}')),
    )

    result = await _run(tool, metrics=metrics)

    assert not result.success
    assert result.error_type == "ResultSchemaViolation"
    assert result.metadata["retry_decision"] == "never"
    assert "authoritative_status" not in result.metadata
    assert _counter(metrics, "tool_result_schema_violation_total") == 1


async def test_unstructured_chinese_result_is_not_schema_violation():
    """四个真实业务工具返回中文文本，非 JSON 不按结构契约误报。"""
    metrics = MetricsCollector()
    tool = ScriptedTool(
        _write_definition(result_schema={"type": "object", "required": ["booking_id"]}),
        lambda _params: asyncio.sleep(0, result=ToolResult.ok("已为您预约呼吸内科门诊。")),
    )

    result = await _run(tool, metrics=metrics)

    assert result.success
    assert "result_schema_violation" not in result.metadata
    assert "authoritative_status" not in result.metadata
    assert _counter(metrics, "tool_result_schema_violation_total") == 0


def test_validate_result_schema_covers_top_level_type_and_property_types():
    """纯函数覆盖 JSON 顶层非 object、字段类型不符、必填缺失。"""
    top_level = ToolResult.ok("[1, 2, 3]")
    assert "顶层必须为 object" in (validate_result_schema(top_level, _read_definition(result_schema={"type": "object"})) or "")

    type_mismatch = ToolResult.ok('{"count": "3"}')
    reason = validate_result_schema(
        type_mismatch,
        _read_definition(result_schema={"properties": {"count": {"type": "integer"}}}),
    )
    assert reason and "类型应为 integer" in reason

    explicit_failure = ToolResult.fail("失败")
    assert validate_result_schema(
        explicit_failure,
        _read_definition(result_schema={"required": ["count"]}),
    ) is None


def test_retry_decision_pure_function_branches():
    """retry_decision 只解释不执行：写永不直接重放，只读仅在确定失败且 safe_idempotent 时可重试。"""
    write = _write_definition()
    read_safe = _read_definition(retry_policy="safe_idempotent")
    read_never = _read_definition(retry_policy="never")

    assert retry_decision(write, ToolResult.ok('{"ok": true}')) == "reconcile_before_retry"
    assert retry_decision(write, ToolResult.fail("超时", error_type="ToolTimeout")) == "reconcile_before_retry"
    assert retry_decision(read_safe, ToolResult.fail("临时错误")) == "retry_safe"
    assert retry_decision(read_safe, ToolResult.fail("超时", error_type="ToolTimeout")) == "never"
    assert retry_decision(read_safe, ToolResult.ok("OK")) == "never"
    assert retry_decision(read_never, ToolResult.fail("临时错误")) == "never"
    assert (
        retry_decision(
            read_never,
            ToolResult.fail("未知", authoritative_status="UNKNOWN"),
        )
        == "never"
    )


# ---------------------------------------------------------------- 5. Coordinator span 留痕


async def test_tool_coordinator_records_b7_span_attributes():
    """ToolCoordinator 把 retry_decision / result_schema_violation / tool_timeout_seconds 留痕到 span。"""
    captured = []
    register_span_sink(captured.append)
    try:
        tool = ScriptedTool(
            _write_definition(timeout_seconds=0.01),
            _never_finish,
        )
        coordinator = ToolCoordinator(
            assistant_to_ollama=AgentEngine._assistant_to_ollama,
            tool_to_ollama=AgentEngine._tool_to_ollama,
        )
        state = TurnState()
        metrics = MetricsCollector()
        result = AgentEngineResultHolder()
        response = ChatTurn(
            text="我来预约",
            tool_calls=[
                LoopToolCall(
                    id="call-b7",
                    name=tool.definition().name,
                    arguments={"dept": "呼吸内科"},
                )
            ],
        )
        set_approval_context(
            ApprovalContext(
                principal=Principal(subject_id="alice", scopes=frozenset(DEFAULT_SCOPES)),
                auth_enabled=True,
            )
        )
        try:
            events = [
                event
                async for event in coordinator.execute_tools(
                    response=response,
                    messages=[{"role": "user", "content": "预约"}],
                    state=state,
                    user_id="alice",
                    trace_id="t-b7-span",
                    result=result,
                    metrics=metrics,
                    max_tool_calls=8,
                    tool_failure_threshold=3,
                    tool_registry={tool.definition().name: tool},
                    task_tracker=None,
                    secure_executor=_executor(tool, metrics=metrics),
                )
            ]
        finally:
            reset_approval_context()

        spans = [s for s in captured if s.name == "tool.execute"]
        assert len(spans) == 1
        attrs = spans[0].attributes
        assert attrs["retry_decision"] == "reconcile_before_retry"
        assert attrs["tool_timeout_seconds"] == 0.01
        assert state.write_results[0]["authoritative_status"] == "UNKNOWN"
        assert _counter(metrics, "tool_unknown_total") == 1
        assert any(getattr(e, "event_type", None) is not None for e in events)
    finally:
        unregister_span_sink(captured.append)
