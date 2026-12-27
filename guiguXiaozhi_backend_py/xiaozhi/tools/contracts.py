"""B6 工具契约启动期守卫 —— 组合根唯一入口。

把「契约体检」与「写工具清单派生一致性」收敛成一个无状态函数，
使组合根无论审批开关与否都在注册完成后 fail-fast，且可独立单测：

  * ``registry.validate_contracts()`` 找出所有字段冲突 / 未声明契约；
  * ``assert_write_tool_names()`` 校验 ``ToolDefinition.effect`` 派生集合与
    ``core/write_tools.WRITE_TOOL_NAMES`` 一致（STARTED / UNKNOWN 保护不漏工具）；
  * 返回派生出的写工具名集合，供启动日志 / 可观测使用。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from xiaozhi.config_guard import ProductionConfigError
from xiaozhi.core.tool import ToolContractError
from xiaozhi.core.write_tools import assert_write_tool_names

if TYPE_CHECKING:
    from xiaozhi.tools.registry import ToolRegistry


def ensure_tool_contracts(registry: "ToolRegistry") -> frozenset:
    """启动期工具契约守卫；失败抛 ``ProductionConfigError``（不静默降级）。"""
    problems = registry.validate_contracts()
    if problems:
        raise ProductionConfigError(
            "工具契约不合规，拒绝启动：\n  - " + "\n  - ".join(problems)
        )
    try:
        return assert_write_tool_names(registry.list_definitions())
    except ToolContractError as exc:
        raise ProductionConfigError(str(exc)) from exc
