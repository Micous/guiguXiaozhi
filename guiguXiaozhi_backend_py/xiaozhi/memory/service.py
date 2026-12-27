"""会话记忆协调层 —— B4（Message ID / Turn ID / revision-CAS）。

对齐《主体Agent生产化架构最终整改方案》Phase 2.2 的职责划分：

    * ``Persister`` 只组装经过校验的消息序列（runtime/persister.py）；
    * ``ConversationStore`` 只保存、读取、清理会话数据并提供 revision / CAS
      与版本冲突语义（memory/store.py）；
    * ``MemoryService``（本模块）负责 Turn 顺序、消息身份与存储协调：
        - 读取历史返回明确 revision，并识别未完成的 Turn；
        - 保存结果能确认本次消息是否已持久化（``SaveOutcome.persisted``）；
        - 未持久化是"模型已回答但记忆未保存"的降级事实，**不是**业务写操作
          结果未知 —— 调用方不得把它折算成任务 UNKNOWN。

本模块无状态、可被并发请求共享同一实例：不保存任何请求级数据，存储实例
由调用方按次传入（与 ModelRunner / LoopController / ToolCoordinator /
RunFinalizer 的协作者约定一致）。
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from xiaozhi.core.message import Message, Role

logger = logging.getLogger(__name__)

__all__ = [
    "LoadedHistory",
    "MemoryService",
    "SaveOutcome",
    "find_incomplete_turn_ids",
    "new_turn_id",
]


def new_turn_id() -> str:
    """生成一次 Run 的 Turn 身份（每次 Run 独立，不复用、不由请求文本派生）。"""
    return f"turn-{secrets.token_hex(12)}"


@dataclass(frozen=True)
class LoadedHistory:
    """一次历史读取的结果：消息、版本号、未完成 Turn 的标识。"""

    messages: List[Message]
    revision: int = 0
    incomplete_turn_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class SaveOutcome:
    """一次 Turn 落库的结果（是否已持久化 + 版本号 / 冲突信息）。"""

    persisted: bool
    revision: int = 0
    conflict: bool = False
    reason: Optional[str] = None


def find_incomplete_turn_ids(messages: Sequence[Message]) -> Tuple[str, ...]:
    """识别历史里未完成的 Turn（只针对带 ``turn_id`` 的消息，按出现顺序）。

    一个完整的 Turn 至少满足：
      * 含 user 消息（请求事实已落库）；
      * 含 assistant 消息（模型/确定性回复已落库）；
      * 所有 ``assistant.tool_calls`` 的 id 都有对应的 tool 结果消息
        （``tool_call_id`` 配对完整）。

    只有 user 没有 assistant（例如 user 落库后、assistant 落库前进程崩溃）
    的 Turn 会被识别出来。历史消息是不可变事实，本函数**不删改**任何消息，
    只把"这个 Turn 不完整"暴露给调用方（不伪造 assistant 回复）。
    """
    order: List[str] = []
    groups: dict = {}
    for message in messages:
        turn_id = getattr(message, "turn_id", None)
        if not turn_id:
            continue
        if turn_id not in groups:
            groups[turn_id] = []
            order.append(turn_id)
        groups[turn_id].append(message)

    incomplete: List[str] = []
    for turn_id in order:
        group = groups[turn_id]
        has_user = any(m.role == Role.USER for m in group)
        has_assistant = any(m.role == Role.ASSISTANT for m in group)
        call_ids = {
            call.id
            for m in group
            if m.role == Role.ASSISTANT
            for call in (m.tool_calls or [])
            if call.id
        }
        result_ids = {
            m.tool_call_id
            for m in group
            if m.role == Role.TOOL and m.tool_call_id
        }
        if has_user and has_assistant and call_ids <= result_ids:
            continue
        incomplete.append(turn_id)
    return tuple(incomplete)


class MemoryService:
    """会话记忆协调者（无状态，可并发共享）。"""

    async def load_history(
        self,
        conversation_store: Any,
        memory_id: str,
        *,
        limit: int = 20,
    ) -> LoadedHistory:
        """读取会话历史，附带明确 revision 与未完成 Turn 识别。

        兼容只实现 ``load``（无 revision / CAS）的旧存储与测试替身：
        此时 revision 按 0 处理，行为与改造前一致。
        """
        loader = getattr(conversation_store, "load_with_revision", None)
        if callable(loader):
            messages, revision = await loader(memory_id, limit=limit)
        else:
            messages, revision = (
                await conversation_store.load(memory_id, limit=limit),
                0,
            )
        message_list = list(messages)
        try:
            revision_value = int(revision or 0)
        except (TypeError, ValueError):
            revision_value = 0
        incomplete = find_incomplete_turn_ids(message_list)
        if incomplete:
            logger.warning(
                "会话 %s 检测到未完成 Turn：%s（历史原样保留，不伪造回复）",
                memory_id,
                ",".join(incomplete),
            )
        return LoadedHistory(
            messages=message_list,
            revision=revision_value,
            incomplete_turn_ids=incomplete,
        )

    async def persist_turn(
        self,
        conversation_store: Any,
        memory_id: str,
        messages: Sequence[Message],
        *,
        turn_id: Optional[str] = None,
    ) -> SaveOutcome:
        """保存一个 Turn 的消息，并把存储结果翻译成明确的持久化结论。

        兼容 ``save`` 返回 ``None`` 的旧存储 / 测试替身（视为已持久化）。
        存储异常仍原样向上抛（由 ``RunFinalizer`` 统一转成 memory 降级事件）。
        """
        message_list = list(messages)
        if turn_id:
            mismatched = [
                m.message_id
                for m in message_list
                if m.turn_id == turn_id and not m.message_id
            ]
            if mismatched:
                logger.warning(
                    "会话 %s Turn %s 存在缺少 message_id 的消息（无法幂等去重）",
                    memory_id,
                    turn_id,
                )
        result = await conversation_store.save(memory_id, message_list)
        if result is None:
            return SaveOutcome(persisted=True, revision=0)
        return SaveOutcome(
            persisted=bool(getattr(result, "persisted", True)),
            revision=int(getattr(result, "revision", 0) or 0),
            conflict=bool(getattr(result, "conflict", False)),
            reason=getattr(result, "reason", None),
        )
