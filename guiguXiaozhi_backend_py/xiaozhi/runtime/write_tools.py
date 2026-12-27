"""写工具清单 —— 兼容转出模块（单一事实来源在 ``xiaozhi.core.write_tools``）。

B3-2 曾把清单放在本模块；B3-3 需要让 ``repositories/task_repo.py`` 的恢复扫描
按写工具收窄 UNKNOWN，为避免仓储层反向依赖 runtime，把常量下沉到 ``core``。
历史导入路径（``from xiaozhi.runtime.write_tools import WRITE_TOOL_NAMES``）保持可用。
"""

from __future__ import annotations

from xiaozhi.core.write_tools import (
    WRITE_TOOL_NAMES,
    assert_write_tool_names,
    derive_write_tool_names,
)

__all__ = ["WRITE_TOOL_NAMES", "assert_write_tool_names", "derive_write_tool_names"]
