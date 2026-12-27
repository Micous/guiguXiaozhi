"""写工具清单 —— 单一事实来源（B3-2 收敛，B3-3 下沉到 core 供仓储层复用）。

此前 `runtime/state.py` 与 `runtime/task_tracker.py` 各自维护一份
``_WRITE_TOOLS = ("预约挂号", "取消预约挂号")``。现在放在 ``core`` 下，
``runtime/write_tools.py`` 仅做兼容转出，避免 repositories → runtime 的反向依赖。

约定：
* 任何「这是不是写操作」的判定（``TurnState.record_write_result`` 的入账
  范围、``TaskTracker.tool_finished`` 的 ``side_effect_committed``、
  ``ToolCoordinator`` 的 STARTED 失败门控、``recover_stale`` 的 UNKNOWN
  收窄）都必须引用本模块；
* ``ToolDefinition.effect`` 声明式标注（方案 §5 B6 工具契约）落地前，
  本清单是唯一权威；届时应把这里改为从注册表派生，而不是继续手工维护。
"""

from __future__ import annotations

WRITE_TOOL_NAMES: frozenset = frozenset({"预约挂号", "取消预约挂号"})
