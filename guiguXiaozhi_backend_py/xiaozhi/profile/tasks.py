"""受控画像后台任务管理器 —— B5（取代无主 ``create_task`` fire-and-forget）。

方案 Phase 2.3 第 1 条：画像抽取不得作为无主 ``create_task`` 直接
fire-and-forget；改为受控后台任务管理器，具备：

  * 并发上限（``asyncio.Semaphore``）；
  * 单任务超时（``asyncio.wait_for``）；
  * 队列上限与拒绝计数（防止异常风暴下无界堆积）；
  * 任务异常记录（不吞掉也不让主对话失败，指标 + 日志可观测）；
  * shutdown 收尾（等待在飞任务完成，超时取消并记录）。

在 ``submit`` 所在的请求 task 中创建包装任务，因此 ``asyncio.create_task``
会继承当前 contextvar（包含 B5 的可信 profile key / trace id），不需要在
队列里传递请求级隐私上下文。

进程内任务队列的边界：服务重启后尚未完成的任务不会自动重放（避免无界重复
执行）；抽取水位持久化在 ``profile_extract_state``，下轮请求最多重抽一次
（事实 upsert 幂等）。若业务要求跨进程可靠执行，再升级为持久化队列 / Outbox。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Dict, Optional, Set

logger = logging.getLogger(__name__)

__all__ = ["ProfileTaskManager"]


class ProfileTaskManager:
    """有界并发、有超时、可 shutdown 的画像后台任务管理器。"""

    def __init__(
        self,
        *,
        max_concurrency: int = 2,
        timeout_seconds: float = 30.0,
        max_pending: int = 64,
        metrics: Any = None,
    ) -> None:
        self.max_concurrency = max(1, int(max_concurrency))
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.max_pending = max(1, int(max_pending))
        self._metrics = metrics
        self._sem: Optional[asyncio.Semaphore] = None
        self._tasks: Set[asyncio.Task] = set()
        self._closing = False
        self._stats: Dict[str, int] = {
            "submitted": 0,
            "completed": 0,
            "failed": 0,
            "timed_out": 0,
            "rejected": 0,
            "shutdown_cancelled": 0,
        }

    def _inc(self, name: str) -> None:
        if self._metrics is not None:
            self._metrics.inc(name)

    def _semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.max_concurrency)
        return self._sem

    def submit(self, coro: Awaitable[Any], *, name: str = "profile_extract") -> bool:
        """提交一个后台任务；超过队列上限或已关闭时拒绝并关闭协程，返回 False。"""
        if self._closing or len(self._tasks) >= self.max_pending:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            self._stats["rejected"] += 1
            self._inc("profile_task_rejected_total")
            logger.warning(
                "画像后台任务被拒绝（%s）：closing=%s active=%d/%d",
                name,
                self._closing,
                len(self._tasks),
                self.max_pending,
            )
            return False
        task = asyncio.create_task(self._guard(coro, name=name))
        self._tasks.add(task)
        task.add_done_callback(self._on_done)
        self._stats["submitted"] += 1
        self._inc("profile_task_submitted_total")
        return True

    async def _guard(self, coro: Awaitable[Any], *, name: str) -> None:
        try:
            async with self._semaphore():
                await asyncio.wait_for(coro, timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            self._stats["timed_out"] += 1
            self._inc("profile_task_timeout_total")
            logger.warning("画像后台任务超时（%s）：%.1fs", name, self.timeout_seconds)
        except asyncio.CancelledError:
            self._stats["shutdown_cancelled"] += 1  # 停机取消计入 shutdown 统计
            raise
        except Exception as exc:
            self._stats["failed"] += 1
            self._inc("profile_task_failed_total")
            logger.warning(
                "画像后台任务异常（%s）：%s: %s", name, type(exc).__name__, exc
            )
        else:
            self._stats["completed"] += 1
            self._inc("profile_task_completed_total")

    def _on_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            # 消费掉可能的异常，避免 "Task exception was never retrieved"
            task.exception()

    async def shutdown(self, *, wait_seconds: float = 5.0) -> None:
        """优雅停机：等待在飞任务，超时取消。重复调用幂等。"""
        self._closing = True
        pending = list(self._tasks)
        if not pending:
            return
        done, still = await asyncio.wait(pending, timeout=max(0.0, wait_seconds))
        if still:
            for task in still:
                task.cancel()
            await asyncio.gather(*still, return_exceptions=True)
            logger.warning("画像后台任务停机时取消 %d 个", len(still))
        else:
            logger.info("画像后台任务已排空：%d 个", len(done))

    @property
    def closing(self) -> bool:
        return self._closing

    def snapshot(self) -> Dict[str, Any]:
        return {
            "active": len(self._tasks),
            "max_concurrency": self.max_concurrency,
            "max_pending": self.max_pending,
            "timeout_seconds": self.timeout_seconds,
            "closing": self._closing,
            **self._stats,
        }
