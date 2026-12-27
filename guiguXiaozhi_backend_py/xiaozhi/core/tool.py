"""工具抽象：Tool ABC / ToolDefinition / ToolResult。

对齐参考项目 mini_harness/core/tool.py，并补上硅谷小智上线需要的字段：
风险等级、所需权限、入参 JSON Schema 的业务校验器挂载点。
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional


class RiskLevel(str, Enum):
    """工具风险等级 —— 权限决策的输入"""

    READ_ONLY = "read_only"     # 只读查询，无副作用
    WRITE = "write"             # 写业务库（预约/取消）
    DESTRUCTIVE = "destructive" # 删除类，需最高等级控制


class ToolContractError(ValueError):
    """工具契约非法 —— 注册期 fail-fast，绝不让执行器在运行时猜副作用。"""


EFFECTS = frozenset({"read_only", "write"})
RETRY_POLICIES = frozenset({"never", "safe_idempotent", "query_before_retry"})
PARAM_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object"})


@dataclass
class ToolResult:
    """工具执行结果"""

    success: bool
    content: str
    execution_time: float = 0.0
    error_type: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_error(self) -> bool:
        return not self.success

    @classmethod
    def ok(cls, content: str, **metadata: Any) -> "ToolResult":
        return cls(success=True, content=content, metadata=metadata)

    @classmethod
    def fail(
        cls,
        content: str,
        error_type: str = "ToolError",
        **metadata: Any,
    ) -> "ToolResult":
        return cls(success=False, content=content, error_type=error_type, metadata=metadata)


@dataclass
class ToolParameter:
    """单个入参定义"""

    name: str
    type: str = "string"
    description: str = ""
    required: bool = True
    enum: Optional[List[Any]] = None

    def to_schema(self) -> Dict[str, Any]:
        schema: Dict[str, Any] = {"type": self.type}
        if self.description:
            schema["description"] = self.description
        if self.enum:
            schema["enum"] = self.enum
        return schema


@dataclass
class ToolDefinition:
    """工具定义 —— 直接可序列化为 Ollama / OpenAI 的 tools 字段。

    Phase 2（审计 4.2）：补上副作用/审批/幂等等契约元数据。原有字段语义与默认值
    保持不变，新字段全部带默认值 —— 灰度关闭时既有工具零改动、行为零变更。
    """

    name: str
    description: str
    parameters: List[ToolParameter] = field(default_factory=list)
    risk_level: RiskLevel = RiskLevel.READ_ONLY
    permissions_required: List[str] = field(default_factory=list)
    timeout_seconds: int = 30
    # ---- 副作用与审批契约 ----
    # effect 留空时由 risk_level 推导；显式写错会在注册时立刻报错，不静默放行
    effect: str = ""
    approval_required: bool = False
    idempotency_required: bool = False
    result_schema: Dict[str, Any] = field(default_factory=dict)
    retry_policy: str = "never"  # never | safe_idempotent | query_before_retry

    def __post_init__(self) -> None:
        # 第一道：构造期基础字段校验（拒绝未知风险/副作用/重试策略）
        if not isinstance(self.risk_level, RiskLevel):
            raise ToolContractError(f"工具 {self.name} 的 risk_level 未知：{self.risk_level!r}")
        if not self.effect:
            self.effect = (
                "read_only" if self.risk_level == RiskLevel.READ_ONLY else "write"
            )
        if self.effect not in EFFECTS:
            raise ToolContractError(f"工具 {self.name} 的 effect 非法：{self.effect!r}")
        if self.retry_policy not in RETRY_POLICIES:
            raise ToolContractError(f"工具 {self.name} 的 retry_policy 非法：{self.retry_policy!r}")

    @property
    def is_write(self) -> bool:
        """是否会产生业务副作用（写库/删除）—— 审批门控与 STARTED 账本的唯一判据"""
        return self.effect == "write"

    @property
    def required_scopes(self) -> List[str]:
        """审计契约名；沿用既有 permissions_required，避免两套字段漂移"""
        return self.permissions_required

    def validate_contract(self) -> Optional[str]:
        """注册期契约体检：返回第一个拒绝原因，全部合规返回 None。

        检查「能不能安全判定」以及「字段之间是否自相矛盾」：
          * ``effect`` 与 ``risk_level`` 必须一致；
          * 写工具必须声明幂等策略，且不得声明 ``safe_idempotent`` 盲目重试
            （结果未知时必须 ``never`` 或 ``query_before_retry``）；
          * 只读工具不得要求审批 / 声明幂等 / 声明 ``query_before_retry``；
          * 超时、参数 schema、权限清单、结果 schema 均需结构合法。

        不强制写工具一律 ``approval_required=True`` —— 审批是否需要由审批开关 +
        ``approval_required`` 显式决定，便于灰度与只读工具平滑接入。
        """
        if not self.name or not self.description:
            return "工具名或描述为空"
        if not isinstance(self.risk_level, RiskLevel):
            return "未知风险级别"
        if self.effect not in EFFECTS:
            return "未知副作用类型"
        if self.risk_level == RiskLevel.READ_ONLY and self.effect != "read_only":
            return "风险等级与副作用冲突：只读风险不能声明 write 副作用"
        if self.risk_level != RiskLevel.READ_ONLY and self.effect != "write":
            return "风险等级与副作用冲突：写/删除风险不能声明 read_only 副作用"
        if self.retry_policy not in RETRY_POLICIES:
            return "未知重试策略"
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(self.timeout_seconds, bool) or self.timeout_seconds <= 0:
            return "工具超时时间必须为正数"
        if not isinstance(self.parameters, (list, tuple)):
            return "参数定义必须为列表"
        seen_params = set()
        for param in self.parameters:
            if not isinstance(param, ToolParameter) or not param.name:
                return "参数定义含空名称或非法条目"
            if param.name in seen_params:
                return f"参数重名：{param.name}"
            seen_params.add(param.name)
            if param.type not in PARAM_TYPES:
                return f"参数 {param.name} 类型非法：{param.type!r}"
        if not isinstance(self.permissions_required, (list, tuple)) or any(
            not isinstance(s, str) or not s.strip() for s in self.permissions_required
        ):
            return "权限清单必须为非空字符串列表"
        if not isinstance(self.result_schema, dict):
            return "结果 schema 必须为对象"
        if self.result_schema and self.result_schema.get("type", "object") != "object":
            return "结果 schema 必须为 object 类型"
        if self.is_write:
            if not self.idempotency_required:
                return "写工具未声明幂等策略"
            if self.retry_policy == "safe_idempotent":
                return "写工具不得声明 safe_idempotent 盲目重试（须为 never 或 query_before_retry）"
        else:
            if self.approval_required:
                return "只读工具不得声明 approval_required"
            if self.idempotency_required:
                return "只读工具不得声明 idempotency_required"
            if self.retry_policy == "query_before_retry":
                return "只读工具不得声明 query_before_retry 重试策略"
        return None

    @property
    def input_schema(self) -> Dict[str, Any]:
        """生成 JSON Schema（object 类型）"""
        return {
            "type": "object",
            "properties": {p.name: p.to_schema() for p in self.parameters},
            "required": [p.name for p in self.parameters if p.required],
        }

    def to_tool_payload(self) -> Dict[str, Any]:
        """转成 Ollama /api/chat 的 tools 数组元素"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


class Tool(ABC):
    """工具抽象基类"""

    @abstractmethod
    async def call(self, params: Dict[str, Any]) -> ToolResult:
        """执行工具"""

    @abstractmethod
    def definition(self) -> ToolDefinition:
        """返回工具定义"""

    # ---------- 便捷实现 ----------

    def name(self) -> str:
        return self.definition().name

    def description(self) -> str:
        return self.definition().description

    def input_schema(self) -> Dict[str, Any]:
        return self.definition().input_schema

    def prevalidate_args(self, args: Dict[str, Any]) -> str:
        """写工具进入审批门控**之前**的参数预校验（默认不校验）。

        返回空串表示放行；返回非空字符串表示"参数不合法"的错误说明。
        只做**不会因模型自我纠正而改变**的确定性校验（例如用户选了本院
        根本不存在的科室），缺字段/格式错这类仍留给工具层回传给模型。

        为什么要有这个钩子：L0 审批门控先生成 PENDING 记录并弹确认窗，
        工具的参数校验却要等用户点确认、带 token 重发后才执行。结果是
        用户核对了一组注定失败的参数（2026-11-12 真机：内科 → 确认 →
        43 秒后被告知没有这个科室）。钩子让门控在弹窗前就否掉这类参数。

        默认空实现 = 所有既有工具零改动、行为零变更。
        """
        return ""

    async def timed_call(self, params: Dict[str, Any]) -> ToolResult:
        """带耗时统计的执行入口"""
        start = time.perf_counter()
        try:
            result = await self.call(params)
        except Exception as exc:  # 兜底：工具异常不外泄，统一转成错误结果
            result = ToolResult.fail(
                f"工具执行异常：{type(exc).__name__}: {exc}",
                error_type=type(exc).__name__,
            )
        result.execution_time = time.perf_counter() - start
        return result
