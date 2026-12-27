"""B3-3：工具取消路径的终态收口（ToolCoordinator 与审批兜底共用）。

取消只表示「调用方不再等待」，**不表示远端写操作已取消**。一旦工具进入
``STARTED`` 之后的任一 await（STARTED 落库、执行、终态落库）被取消，都必须
把记录收口到可对账的终态，绝不能让 ``STARTED`` 悬挂：

* 执行已返回（结果已知）→ 按真实结果落终态（含 ``authoritative_status`` 与
  ``audit_after_failed`` 的待核查标记）；
* 写工具结果未知 → ``UNKNOWN`` 待对账（任务由 ``tracker.has_unknown_write`` 收口）；
* 写工具连 ``tool_execution_id`` 都未拿到（取消在 STARTED 落库 await 上）→
  任务级标记 unknown write，STARTED 记录由 ``recover_stale`` 收敛；
* 只读工具 → ``FAILED``（或按已知结果），不制造 phantom UNKNOWN。

真机发现（B3-3）：在 Starlette/anyio 取消作用域里，直接 ``await run_sync_io``
会被再次取消（排队中的工作项甚至还没进线程池就被取消），导致终态写不进去。
因此本模块的落库一律走 ``run_sync_io_protected``（shield + 后台继续完成），
且任务级标志（unknown_write / needs_review）在调度前**同步置位**，
保证 engine 的 finally 立刻读到正确终态判定，不依赖线程调度时机。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from xiaozhi.core.tool import ToolResult
from xiaozhi.ops.bounded_io import run_sync_io_protected
from xiaozhi.runtime.write_tools import WRITE_TOOL_NAMES

logger = logging.getLogger(__name__)


async def settle_cancelled_tool(
    *,
    tracker: Any,
    metrics: Any,
    tool_exec_id: Optional[str],
    tool_name: str,
    tool_result: Optional[ToolResult],
    result_known: bool,
    log_context: str,
) -> None:
    """取消路径：把本次工具执行收口到确定终态。"""
    meta = (
        (tool_result.metadata or {})
        if (result_known and tool_result is not None)
        else {}
    )

    if result_known and tool_result is not None:
        if meta.get("audit_after_failed"):
            flag_review = getattr(tracker, "flag_needs_review", None)
            if flag_review is not None:
                flag_review("audit_after_failed")
            tracker_mark = getattr(tracker, "mark_needs_review", None)
            if tracker_mark is not None:
                await run_sync_io_protected(tracker_mark, "audit_after_failed")
        if meta.get("authoritative_status") == "UNKNOWN":
            flag_unknown = getattr(tracker, "flag_unknown_write", None)
            if flag_unknown is not None and tool_name in WRITE_TOOL_NAMES:
                flag_unknown()
        if tracker is not None and tool_exec_id:
            finish_kwargs: dict = {"success": tool_result.success}
            if meta.get("authoritative_status") is not None:
                finish_kwargs["authoritative_status"] = meta["authoritative_status"]
            await run_sync_io_protected(
                tracker.tool_finished, tool_exec_id, tool_name, **finish_kwargs
            )
        logger.warning(
            "工具执行已返回但收尾被取消，已按真实结果落终态：%s", log_context
        )
        return

    if tool_name in WRITE_TOOL_NAMES:
        if metrics is not None:
            metrics.inc("tool_unknown_total")
        flag_unknown = getattr(tracker, "flag_unknown_write", None)
        if flag_unknown is not None:
            flag_unknown()
        if tool_exec_id:
            tracker_unknown = getattr(tracker, "tool_unknown", None)
            if tracker_unknown is not None:
                await run_sync_io_protected(
                    tracker_unknown,
                    tool_exec_id,
                    tool_name,
                    reason="client_cancelled",
                )
            logger.warning("写工具执行被取消，结果转 UNKNOWN 待对账：%s", log_context)
            return
        marker = getattr(tracker, "mark_unknown_write", None)
        if marker is not None:
            await run_sync_io_protected(marker, "client_cancelled")
        logger.warning(
            "写工具 STARTED 落库阶段被取消，任务标记 UNKNOWN 待对账"
            "（STARTED 记录由恢复扫描收敛）：%s",
            log_context,
        )
        return

    if tracker is not None and tool_exec_id:
        await run_sync_io_protected(
            tracker.tool_finished, tool_exec_id, tool_name, success=False
        )
    logger.warning("只读工具执行被取消，已安全收尾：%s", log_context)
