"""一次 Run 的收尾协作者 —— B3-4 从 ``EnginePhases`` 抽出。

职责边界（对齐《主体Agent生产化架构最终整改方案》§4 P1-1.1 与
《B3-调研与分批实施方案》§3 B3-4 行）：

    * ``finalize_response_gate``：写操作收尾的确定性门控（Phase 4 / P0-05）；
    * ``persist_and_extract``：会话落库（失败不阻断）+ 患者画像抽取钩子；
    * ``finalize(outcome, ...)``：指标收口、任务终态化（B3-3 终态语义）与
      ``AgentEndEvent``。

**不负责**：主循环、工具执行、取消/异常路径的兜底收尾（那条路径在
``AgentEngine.run()`` 的 ``finally`` 里，物理上不能 yield，也不补发
``AgentEndEvent``）。

跨文件依赖的处理：三个阶段的全部运行时依赖（``metrics`` / ``persister`` /
``conversation_store`` / ``profile_service`` / ``memory_service`` /
``profile_task_manager`` / ``task_tracker``）都由 ``EnginePhases`` 的委托壳
**按每次调用传入**，协作者实例本身不保存任何请求级状态（与 ModelRunner /
LoopController / ToolCoordinator 一致），因此构造后替换引擎依赖的既有装配与
单测方式继续生效。

终态语义（B3-3 定死，本批只平移不改语义）：``finalize`` 的第一个参数
``outcome`` 是 Run 级事实（``completed`` / ``cancelled`` / ``error`` /
``generator_closed``），由持有权威 outcome 的调用方显式传入；正常路径与
三个短路分支都传 ``completed``，终态再按 B3-3 的优先级由
``result.error`` / ``state.needs_review`` / ``state.has_unknown_write`` /
``state.approval_required`` 收敛。非 ``completed`` 分支的口径与
``AgentEngine.run()`` 的 ``finally`` 兜底完全一致（取消 ≠ 写已取消）。

方法体自 ``engine_phases.py`` 逐字平移，仅 ``self.xxx`` → 显式参数替换。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, AsyncIterator, List

if TYPE_CHECKING:  # 仅供类型标注，避免与 engine.py 循环导入
    from xiaozhi.runtime.engine import AgentEngineResultHolder

from xiaozhi.core.event import (
    AgentEndEvent,
    DegradedEvent,
    Event,
    TextResponseEvent,
)
from xiaozhi.core.message import Message
from xiaozhi.memory.service import MemoryService
from xiaozhi.ops.bounded_io import run_sync_io_protected
from xiaozhi.profile.tasks import ProfileTaskManager
from xiaozhi.reliability.tracing import trace_span
from xiaozhi.runtime.response_gate import curate_final_reply
from xiaozhi.runtime.state import TurnState

logger = logging.getLogger(__name__)

_DEFAULT_MEMORY_SERVICE = MemoryService()
# B5：即使测试/独立调用未装配 ProfileTaskManager，也走受控默认管理器，
# 不再出现无主 asyncio.create_task fire-and-forget。
_DEFAULT_PROFILE_TASK_MANAGER = ProfileTaskManager()


def terminal_status(
    outcome: str,
    *,
    result: "AgentEngineResultHolder",
    state: TurnState,
) -> str:
    """把 Run 级 outcome 与请求级事实收敛成任务终态（B3-3 语义，逐字保留）。

    ``completed``（正常收尾 / 短路收尾）沿用 B3-3 定死的优先级：
    ``FAILED → NEEDS_REVIEW → UNKNOWN → WAITING_APPROVAL → SUCCEEDED``；
    非 ``completed``（取消 / 断开 / 未处理异常）与 ``run()`` 的 ``finally``
    兜底同口径：``NEEDS_REVIEW → UNKNOWN → CANCELLED → FAILED → SUCCEEDED``。
    """
    if outcome == "completed":
        if result.error:
            return "FAILED"
        if state.needs_review:
            return "NEEDS_REVIEW"
        if state.has_unknown_write:
            return "UNKNOWN"
        if state.approval_required:
            return "WAITING_APPROVAL"
        return "SUCCEEDED"
    if state.needs_review:
        return "NEEDS_REVIEW"
    if state.has_unknown_write:
        return "UNKNOWN"
    if outcome in ("cancelled", "generator_closed"):
        return "CANCELLED"
    if outcome == "error":
        return "FAILED"
    return "SUCCEEDED"


class RunFinalizer:
    """收尾三阶段的无状态执行者（可被并发请求共享同一实例）。"""

    async def finalize_response_gate(
        self,
        *,
        state: TurnState,
        result: "AgentEngineResultHolder",
        trace_id: str,
        metrics,
    ) -> AsyncIterator[Event]:
        """写操作请求收尾的确定性门控（Phase 4 / P0-05）。

        纠正重试是"逼模型再说一次"（可能再漏），本阶段不看模型说什么，
        只看**业务事实**（state.write_results）：本请求没有真实执行写操作，
        最终回复里就绝不允许站着一句完成态承诺 —— 漏判的换皮句式在这里
        被整段替换，而不是只追加免责声明（审计 P0-05 验收 5）。
        审批短路轮不走这里（clean 文案本就是结构化结果）。
        """
        if not state.write_operation or state.approval_required:
            return
        curated, reason = curate_final_reply(state, result.text)
        if reason is None:
            return
        if curated == result.text:
            # 文本已经是裁决结果（例：审批兜底执行时按 UNKNOWN 规则生成的
            # 固定文案）—— 再下发一遍会让用户在界面上看到同一句两遍。
            return
        logger.warning(
            "Response Gate 替换最终回复：trace=%s reason=%s", trace_id, reason
        )
        metrics.inc("response_gate_blocks")
        result.text = curated
        # 落库的最终回复同步替换 —— 被拦下的承诺文本绝不能进历史
        # （教训：叙述/谎话进历史就是教模型照抄）
        state.set_final_reply(curated)
        yield TextResponseEvent(trace_id=trace_id, metadata={"delta": curated})
        yield DegradedEvent(
            trace_id=trace_id,
            metadata={"component": "response_gate", "reason": reason},
        )

    async def persist_and_extract(
        self,
        *,
        memory_id: str,
        history: List[Message],
        user_input: str,
        state: TurnState,
        result: "AgentEngineResultHolder",
        trace_id: str,
        persister,
        conversation_store,
        profile_service,
        memory_service=None,
        metrics=None,
        profile_task_manager=None,
    ) -> AsyncIterator[Event]:
        """落库（失败不阻断，组装逻辑见 runtime/persister.py）+ 画像抽取钩子。

        B4：经 ``MemoryService.persist_turn`` 保存并确认持久化结果 ——
        ``persisted=False``（例如非 strict 的 Mongo 在 CAS 冲突重试耗尽后
        放弃写入）按 memory 降级事件暴露，且不触发画像抽取；"记忆未保存"是
        降级事实，**不是**业务写操作结果未知（后者由 state 的写结果账本 /
        任务 UNKNOWN 表达，两者不混）。
        """
        memory_service = memory_service or _DEFAULT_MEMORY_SERVICE
        run_id = getattr(state, "run_id", None)
        turn_id = getattr(state, "turn_id", None)
        with trace_span("memory.write", trace_id=trace_id) as write_span:
            try:
                new_messages = persister.build(
                    history,
                    user_input,
                    state,
                    result.tool_calls,
                    fallback_text=result.text,
                    run_id=run_id,
                    turn_id=turn_id,
                )
                outcome = await memory_service.persist_turn(
                    conversation_store,
                    memory_id,
                    new_messages,
                    turn_id=turn_id,
                )
                if not outcome.persisted:
                    write_span.set_error(f"memory not persisted: {outcome.reason}")
                    result.degraded = True
                    if metrics is not None:
                        metrics.inc("memory_save_not_persisted_total")
                    logger.warning(
                        "会话 %s 消息未持久化：trace=%s reason=%s conflict=%s",
                        memory_id,
                        trace_id,
                        outcome.reason,
                        outcome.conflict,
                    )
                    yield DegradedEvent(
                        trace_id=trace_id,
                        metadata={
                            "component": "memory",
                            "reason": outcome.reason or "not_persisted",
                        },
                    )
                    return
                # ---- 画像抽取（B5：受控后台任务，不再是无主 create_task）----
                # 落库成功后才提交；在请求 task 内创建包装任务以继承可信
                # profile_key contextvar；失败/超时/拒绝由管理器统一记录。
                if profile_service is not None:
                    task_manager = (
                        profile_task_manager or _DEFAULT_PROFILE_TASK_MANAGER
                    )
                    task_manager.submit(
                        profile_service.maybe_extract(
                            user_input, new_messages, trace_id=trace_id
                        ),
                        name="profile_extract",
                    )
            except Exception as exc:
                write_span.set_error(f"{type(exc).__name__}: {exc}")
                result.degraded = True
                if metrics is not None:
                    metrics.inc("memory_save_not_persisted_total")
                yield DegradedEvent(
                    trace_id=trace_id,
                    metadata={"component": "memory", "error": str(exc)},
                )

    async def finalize(
        self,
        outcome: str,
        *,
        result: "AgentEngineResultHolder",
        state: TurnState,
        turns: int,
        trace_id: str,
        started: float,
        metrics,
        task_tracker: Any,
    ) -> AsyncIterator[Event]:
        """指标收口 + 任务终态化 + AgentEnd 结束事件。

        ``outcome`` 是 Run 级事实（由调用方显式传入）；终态映射见
        :func:`terminal_status`。
        """
        metrics.observe("request_duration_ms", (time.monotonic() - started) * 1000)
        if result.error:
            metrics.inc("errors_total")
        if result.degraded:
            metrics.inc("degraded_total")

        # ---- Phase 5：任务终态化（B3-3 终态语义）----
        # 优先级：异常 → FAILED；执行后审计失败 → NEEDS_REVIEW（待核查）；
        # 写工具结果未核实 → UNKNOWN（待对账）；审批短路 → WAITING_APPROVAL；
        # 其余 → SUCCEEDED。取消/客户端断开由 run() 的 finally 收口（不经过这里）。
        # 短路分支在 task_tracker.begin() 之前返回，state.task_id 为空 → 不收尾。
        tracker = getattr(state, "task_tracker", None)
        if tracker is None and state.task_id:
            tracker = task_tracker
        if tracker is not None and getattr(tracker, "task_id", None):
            status = terminal_status(outcome, result=result, state=state)
            # B3-3：先同步锁定终态（取消竞态下 finally 不会改写），再取消免疫落库
            tracker.lock_status(status)
            done, _ = await run_sync_io_protected(tracker.finish, status)
            if not done:
                raise asyncio.CancelledError

        yield AgentEndEvent(
            trace_id=trace_id,
            metadata={
                "turns": turns,
                "tool_calls": [c.name for c in result.tool_calls],
                "text_length": len(result.text),
                "degraded": result.degraded,
                "corrective_retries": state.corrective_used,
                "approval_auto_executed": state.approval_auto_executed,
            },
        )
