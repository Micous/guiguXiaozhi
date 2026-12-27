"""工具注册中心 —— 对齐参考项目 mini_harness/tools/registry.py。

除了注册与查找，还负责：
  * 缓存工具的 JSON Schema（模型每次请求都要带，省得重复构造）
  * 给出**给模型看的**工具清单
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from xiaozhi.core.tool import Tool, ToolContractError, ToolDefinition
from xiaozhi.core.write_tools import derive_write_tool_names


class ToolRegistry:
    """工具注册中心（B6：注册期即执行契约校验，非法工具不得入表）"""

    def __init__(self) -> None:
        self._tools: Dict[str, Tool] = {}
        self._definitions: Dict[str, ToolDefinition] = {}

    def register(self, tool: Tool, *, strict: bool = True) -> None:
        """注册工具。

        默认 ``strict=True``：契约体检不通过立即抛 ``ToolContractError``，
        绝不让非法定义混进注册表、留到运行时靠执行器猜副作用。
        ``strict=False`` 仅供契约体检测试构造非法定义后验证 ``validate_contracts``。
        """
        definition = tool.definition()
        if strict:
            reason = definition.validate_contract()
            if reason:
                raise ToolContractError(f"{definition.name}: {reason}")
        if definition.name in self._definitions:
            raise ToolContractError(f"工具重名注册：{definition.name}")
        self._tools[definition.name] = tool
        self._definitions[definition.name] = definition

    def register_all(self, tools: List[Tool], *, strict: bool = True) -> None:
        for tool in tools:
            self.register(tool, strict=strict)

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def definition(self, name: str) -> Optional[ToolDefinition]:
        return self._definitions.get(name)

    def list_tools(self) -> List[Tool]:
        return list(self._tools.values())

    def list_definitions(self) -> List[ToolDefinition]:
        return list(self._definitions.values())

    def tool_payloads(self) -> List[Dict[str, Any]]:
        """转成 Ollama /api/chat 的 tools 数组"""
        return [d.to_tool_payload() for d in self._definitions.values()]

    def write_tool_names(self) -> frozenset:
        """从 ``effect`` 派生写工具名集合（B6 唯一真相来源）。"""
        return derive_write_tool_names(self._definitions.values())

    def validate_contracts(self) -> List[str]:
        """B6：注册期契约体检，返回全部问题（组合根无论审批开关都 fail-fast）。

        不做静默降级：未知风险级别 / 字段冲突 / 未声明幂等的写工具，宁可拒绝
        启动也不能让执行器在运行时猜「这个工具到底能不能写」。
        """
        problems: List[str] = []
        for name, definition in self._definitions.items():
            reason = definition.validate_contract()
            if reason:
                problems.append(f"{name}: {reason}")
        return problems

    def __len__(self) -> int:
        return len(self._tools)
