"""B6 护栏：ToolDefinition 契约、注册期 fail-fast 与写工具清单派生。

对应《主体Agent生产化架构最终整改方案》Phase 3.1 / 批次表 B6：
  * ``effect`` 成为「是不是写操作」的唯一真相来源，写工具清单从注册表派生并在
    组合根做一致性断言（STARTED / UNKNOWN 保护不漏工具）；
  * ``ToolDefinition.validate_contract`` 覆盖字段冲突、超时、参数 schema、
    权限清单、结果 schema、幂等与重试策略；
  * ``ToolRegistry.register`` 默认注册期 fail-fast，非法定义不得入表；
  * ``ensure_tool_contracts`` 无论审批开关与否都在组合根执行。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from xiaozhi.config_guard import ProductionConfigError  # noqa: E402
from xiaozhi.core.tool import (  # noqa: E402
    EFFECTS,
    PARAM_TYPES,
    RETRY_POLICIES,
    RiskLevel,
    Tool,
    ToolContractError,
    ToolDefinition,
    ToolParameter,
    ToolResult,
)
from xiaozhi.core.write_tools import (  # noqa: E402
    WRITE_TOOL_NAMES,
    assert_write_tool_names,
    derive_write_tool_names,
)
from xiaozhi.tools.appointment_tools import (  # noqa: E402
    BookAppointmentTool,
    CancelAppointmentTool,
    QueryDoctorsTool,
    QuerySlotTool,
)
from xiaozhi.tools.contracts import ensure_tool_contracts  # noqa: E402
from xiaozhi.tools.registry import ToolRegistry  # noqa: E402


class _StubTool(Tool):
    def __init__(self, definition: ToolDefinition) -> None:
        self._definition = definition

    def definition(self) -> ToolDefinition:
        return self._definition

    async def call(self, params):
        return ToolResult.ok("ok")


def _real_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register_all(
        [
            BookAppointmentTool(None, None, object()),
            QuerySlotTool(None, object()),
            QueryDoctorsTool(object()),
            CancelAppointmentTool(None),
        ]
    )
    return registry


def _defn(**kwargs) -> ToolDefinition:
    base = {
        "name": "测试工具",
        "description": "测试描述",
        "parameters": [ToolParameter("x", "string", "参数")],
    }
    base.update(kwargs)
    return ToolDefinition(**base)


# ---------- 1. 真实工具契约与派生清单 ----------


def test_real_tools_contracts_and_derived_write_names():
    registry = _real_registry()
    assert registry.validate_contracts() == []
    derived = registry.write_tool_names()
    assert derived == WRITE_TOOL_NAMES == frozenset({"预约挂号", "取消预约挂号"})
    assert derive_write_tool_names(registry.list_definitions()) == derived
    assert assert_write_tool_names(registry.list_definitions()) == derived
    assert ensure_tool_contracts(registry) == derived


def test_effect_derived_from_risk_level():
    assert _defn(risk_level=RiskLevel.READ_ONLY).effect == "read_only"
    assert _defn(risk_level=RiskLevel.WRITE).effect == "write"
    assert _defn(risk_level=RiskLevel.DESTRUCTIVE).effect == "write"
    assert _defn(risk_level=RiskLevel.WRITE, idempotency_required=True).is_write is True
    assert _defn(risk_level=RiskLevel.READ_ONLY).is_write is False


# ---------- 2. 构造期基础校验 ----------


@pytest.mark.parametrize("kw", [
    {"risk_level": "high_write"},
    {"effect": "delete"},
    {"retry_policy": "blind_retry"},
])
def test_constructor_rejects_unknown_enum_values(kw):
    with pytest.raises(ToolContractError):
        _defn(**kw)


# ---------- 3. validate_contract 字段冲突体检 ----------


@pytest.mark.parametrize("kw,reason", [
    ({"name": "", "description": "d"}, "工具名或描述为空"),
    ({"description": ""}, "工具名或描述为空"),
    ({"risk_level": RiskLevel.READ_ONLY, "effect": "write"}, "风险等级与副作用冲突"),
    ({"risk_level": RiskLevel.WRITE, "effect": "read_only"}, "风险等级与副作用冲突"),
    ({"risk_level": RiskLevel.DESTRUCTIVE, "effect": "read_only"}, "风险等级与副作用冲突"),
    ({"timeout_seconds": 0}, "超时时间必须为正数"),
    ({"timeout_seconds": -3}, "超时时间必须为正数"),
    ({"timeout_seconds": True}, "超时时间必须为正数"),
    ({"parameters": [ToolParameter("x"), ToolParameter("x")]}, "参数重名"),
    ({"parameters": [ToolParameter("", "string")]}, "参数定义含空名称"),
    ({"parameters": [ToolParameter("x", "blob")]}, "类型非法"),
    ({"permissions_required": [""]}, "权限清单必须为非空字符串列表"),
    ({"permissions_required": [123]}, "权限清单必须为非空字符串列表"),
    ({"result_schema": {"type": "array"}}, "结果 schema 必须为 object 类型"),
    ({"result_schema": ["not", "a", "dict"]}, "结果 schema 必须为对象"),
    ({"risk_level": RiskLevel.WRITE}, "写工具未声明幂等策略"),
    ({"risk_level": RiskLevel.WRITE, "idempotency_required": True, "retry_policy": "safe_idempotent"}, "写工具不得声明 safe_idempotent"),
    ({"risk_level": RiskLevel.READ_ONLY, "approval_required": True}, "只读工具不得声明 approval_required"),
    ({"risk_level": RiskLevel.READ_ONLY, "idempotency_required": True}, "只读工具不得声明 idempotency_required"),
    ({"risk_level": RiskLevel.READ_ONLY, "retry_policy": "query_before_retry"}, "只读工具不得声明 query_before_retry"),
])
def test_validate_contract_rejects_conflicts(kw, reason):
    defn = _defn(**kw)
    assert reason in (defn.validate_contract() or "")


def test_validate_contract_accepts_valid_write_and_readonly():
    assert _defn(risk_level=RiskLevel.READ_ONLY).validate_contract() is None
    assert _defn(
        risk_level=RiskLevel.READ_ONLY,
        retry_policy="safe_idempotent",
        timeout_seconds=10,
        result_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
    ).validate_contract() is None
    assert _defn(
        risk_level=RiskLevel.WRITE,
        approval_required=True,
        idempotency_required=True,
        retry_policy="query_before_retry",
        permissions_required=["appointment:write"],
    ).validate_contract() is None
    assert _defn(
        risk_level=RiskLevel.WRITE,
        idempotency_required=True,
        retry_policy="never",
    ).validate_contract() is None


def test_validate_contract_catches_tampered_fields_after_construction():
    """绕过 __post_init__ 篡改字段时 validate_contract 仍能报出。"""
    defn = _defn(risk_level=RiskLevel.READ_ONLY)
    defn.effect = "write"
    assert "风险等级与副作用冲突" in (defn.validate_contract() or "")
    defn.risk_level = "high_write"  # type: ignore[assignment]
    assert "未知风险级别" in (defn.validate_contract() or "")
    defn.risk_level = RiskLevel.READ_ONLY
    defn.effect = "read_only"
    defn.retry_policy = "magic"  # type: ignore[assignment]
    assert "未知重试策略" in (defn.validate_contract() or "")


# ---------- 4. 注册表注册期 fail-fast ----------


def test_register_rejects_invalid_contract_by_default():
    registry = ToolRegistry()
    bad = _StubTool(_defn(risk_level=RiskLevel.WRITE))  # 未声明幂等
    with pytest.raises(ToolContractError, match="未声明幂等"):
        registry.register(bad)
    assert len(registry) == 0
    assert registry.validate_contracts() == []


def test_register_strict_false_allows_bad_definition_for_health_check():
    registry = ToolRegistry()
    bad = _StubTool(_defn(risk_level=RiskLevel.WRITE))
    registry.register(bad, strict=False)
    assert len(registry) == 1
    assert any("未声明幂等" in p for p in registry.validate_contracts())
    with pytest.raises(ProductionConfigError, match="未声明幂等"):
        ensure_tool_contracts(registry)


def test_register_rejects_duplicate_tool_name():
    registry = ToolRegistry()
    registry.register(_StubTool(_defn(name="重复")))
    with pytest.raises(ToolContractError, match="工具重名注册"):
        registry.register(_StubTool(_defn(name="重复")))


def test_write_tool_names_derived_from_effect():
    registry = ToolRegistry()
    registry.register(_StubTool(_defn(name="只读", risk_level=RiskLevel.READ_ONLY)))
    registry.register(_StubTool(_defn(name="写", risk_level=RiskLevel.WRITE, idempotency_required=True)))
    assert registry.write_tool_names() == frozenset({"写"})
    assert derive_write_tool_names(registry.list_definitions()) == frozenset({"写"})


# ---------- 5. 启动期守卫（fail-closed） ----------


def test_assert_write_tool_names_catches_new_unguarded_write_tool():
    registry = _real_registry()
    registry.register(
        _StubTool(_defn(name="新写工具", risk_level=RiskLevel.WRITE, idempotency_required=True))
    )
    with pytest.raises(ToolContractError, match="新增未登记写工具"):
        assert_write_tool_names(registry.list_definitions())
    with pytest.raises(ProductionConfigError, match="STARTED / UNKNOWN 保护会漏"):
        ensure_tool_contracts(registry)


def test_assert_write_tool_names_catches_missing_existing_write_tool():
    registry = ToolRegistry()
    registry.register(_StubTool(_defn(name="查询是否有号源", risk_level=RiskLevel.READ_ONLY)))
    with pytest.raises(ToolContractError, match="注册表未声明的既有写工具"):
        assert_write_tool_names(registry.list_definitions())


def test_contract_constants_are_closed_sets():
    assert EFFECTS == frozenset({"read_only", "write"})
    assert RETRY_POLICIES == frozenset({"never", "safe_idempotent", "query_before_retry"})
    assert "string" in PARAM_TYPES and "object" in PARAM_TYPES
