"""写工具清单 —— B6 起由 ``ToolDefinition.effect`` 派生并做启动期一致性校验。

历史：B3-2 把 ``runtime/state.py`` 与 ``runtime/task_tracker.py`` 各自维护的
``_WRITE_TOOLS = ("预约挂号", "取消预约挂号")`` 收敛到本模块，
``runtime/write_tools.py`` 仅做兼容转出，避免 repositories → runtime 的反向依赖。

B6 契约：
* 任何「这是不是写操作」的判定（``TurnState.record_write_result`` 的入账
  范围、``TaskTracker.tool_finished`` 的 ``side_effect_committed``、
  ``ToolCoordinator`` 的 STARTED 失败门控、``recover_stale`` 的 UNKNOWN
  收窄）都必须引用本模块；
* 运行时的**唯一真相来源**是 ``ToolDefinition.effect == "write"``：组合根在
  注册完全部工具后调用 ``assert_write_tool_names``，比对注册表派生集合与
  ``WRITE_TOOL_NAMES`` 快照；新增写工具若漏声明 ``effect="write"`` 或漏同步
  本清单，启动直接 fail-closed，绝不出现「没有 STARTED / UNKNOWN 保护的写工具」；
* 保留静态快照是为了让无注册表的单测替身（FakeStore / FakeRegistry）仍能
  复用同一份写工具名，不引入运行时全局可变状态。
"""

from __future__ import annotations

from typing import Iterable

from xiaozhi.core.tool import ToolContractError, ToolDefinition

WRITE_TOOL_NAMES: frozenset = frozenset({"预约挂号", "取消预约挂号"})


def derive_write_tool_names(definitions: Iterable[ToolDefinition]) -> frozenset:
    """从工具定义的 ``effect`` 派生写工具名集合（唯一真相来源）。"""
    return frozenset(d.name for d in definitions if d.is_write)


def assert_write_tool_names(definitions: Iterable[ToolDefinition]) -> frozenset:
    """校验注册表派生集合与本快照一致；不一致直接拒绝启动（fail-closed）。"""
    derived = derive_write_tool_names(definitions)
    if derived != WRITE_TOOL_NAMES:
        missing = sorted(WRITE_TOOL_NAMES - derived)
        unexpected = sorted(derived - WRITE_TOOL_NAMES)
        raise ToolContractError(
            "写工具清单与 ToolDefinition.effect 不一致（STARTED / UNKNOWN 保护会漏）："
            f" 注册表未声明的既有写工具={missing}，新增未登记写工具={unexpected}"
        )
    return derived
