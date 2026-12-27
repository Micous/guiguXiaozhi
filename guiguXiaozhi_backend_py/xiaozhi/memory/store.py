"""对话记忆存储。

抽象成接口，提供三种实现：
  * MongoConversationStore —— 生产用（与 Java 版同一个库，可同库对比）
  * FileConversationStore  —— Mongo 不可用时的降级（本地文件）
  * InMemoryConversationStore —— 单元测试用

与 LangChain4j 的 MessageWindowChatMemory 等价：
  * 存完整消息（含工具调用与工具结果）
  * 读取时只取最近 N 条（滑动窗口）

健壮性（2026-11-10 审计加固）：
  * 同一 memory_id 的写操作经 asyncio.Lock 串行化 —— 并发请求不再互相覆盖丢消息；
  * save 按 max_messages 截断 —— 历史不再无限增长；
  * Mongo 异常记日志并计数，不再静默吞掉；
  * File 实现用"临时文件 + 原子替换"，进程崩溃不会写坏 JSON；
  * Resilient 降级后按冷却期自动重试主存储，成功即回归（不再一降到底）。

Phase 5（2026-11-11 审计 P1-01 加固）：
  * ``strict=True``：读写失败抛 ``RepositoryUnavailable``，不再把存储故障
    伪装成"新会话/空历史"；production 组合根必须用 strict 且不包 Resilient
    （Mongo 挂了 → 聊天 503 快速失败，绝不静默降级到本地文件）；
  * Mongo 文档带 ``version`` 字段做 CAS 条件更新 —— 跨实例并发保存同一
    会话时，过期写入不会直接覆盖；
  * ``ping()``：有界存活探测（chat 前置探活 → 503、/ready 探针复用）。

B4（Message ID / Turn ID / revision-CAS）：
  * 合并去重**只按 ``message_id``**，不再按文本内容签名 —— 用户连续两次
    输入同一句话是两条合法消息，内容相同不代表同一条消息；
  * 每次写入在 CAS 成功后 ``revision + 1``；读取用 ``load_with_revision``
    返回明确版本；``save`` 返回 :class:`SaveResult`（本次消息是否已持久化），
    调用方据此区分"记忆未保存"与"业务写操作结果未知"；
  * 新消息（``sequence is None``）在写入时按会话内最大 ``sequence`` 递增
    分配序号，跨实例由 CAS 串行化保证单调；
  * 重放同一批消息（相同 ``message_id``）时合并结果与库内一致 → 不产生
    写入、``revision`` 不变（幂等）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from xiaozhi.ops.bounded_io import get_bounded_io

from xiaozhi.core.message import Message
from xiaozhi.repositories.errors import (
    PersistenceError,
    RepositoryError,
    RepositoryUnavailable,
)

logger = logging.getLogger(__name__)


class ConcurrentWriteConflict(RepositoryError):
    """会话 CAS 并发写保护重试耗尽 —— 过期写入被拒绝且合并失败。

    调用方应重试整个请求（下一轮 load 会拿到最新版本再改写）；
    绝不能用旧快照继续覆盖（那会丢掉别的实例刚写的消息）。
    """

    def __init__(self, message: str = "会话并发写冲突，请重试") -> None:
        super().__init__("concurrent_write_conflict", message)


@dataclass(frozen=True)
class SaveResult:
    """一次会话写入的结果（B4）。

    ``persisted`` 为 False 表示本次消息**没有**写进存储（例如非 strict 的
    Mongo 在 CAS 冲突重试耗尽后放弃写入）—— 调用方必须把"记忆未保存"作为
    降级事实暴露出来，不能当成成功，也不能与"业务写操作结果未知"混为一类。
    """

    persisted: bool
    revision: int = 0
    conflict: bool = False
    reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "persisted": self.persisted,
            "revision": self.revision,
            "conflict": self.conflict,
            "reason": self.reason,
        }


def _merge_messages(ours: List[Message], theirs: List[Message]) -> List[Message]:
    """合并两份会话历史：theirs（库里最新）为基底，ours 里库里没有的消息追加在后。

    B4：**只按 ``message_id`` 判等**。内容相同但 ``message_id`` 不同 = 两条
    合法消息（用户连续两次说"你好"），必须都保留；``message_id`` 相同 =
    同一条消息（重放/重试），只保留库里那一份，绝不重复写。
    ``message_id`` 为空的消息无法证明身份，按"互不相同"处理（保守追加）。
    """
    seen = {m.message_id for m in theirs if m.message_id}
    merged = list(theirs)
    for message in ours:
        message_id = message.message_id
        if message_id and message_id in seen:
            continue
        merged.append(message)
        if message_id:
            seen.add(message_id)
    return merged


def _assign_sequences(messages: List[Message]) -> List[Message]:
    """为尚未分配 ``sequence`` 的消息按顺序分配会话内单调序号。

    已有 ``sequence`` 的消息（库里读出的历史）保持原值；新消息从当前最大
    序号往后递增。返回新列表（不原地改调用方对象）。
    """
    base = max(
        (m.sequence for m in messages if isinstance(m.sequence, int)), default=0
    )
    next_sequence = base
    assigned: List[Message] = []
    for message in messages:
        if message.sequence is None:
            next_sequence += 1
            assigned.append(replace(message, sequence=next_sequence))
        else:
            next_sequence = max(next_sequence, message.sequence)
            assigned.append(message)
    return assigned


def _same_identity(ours: List[Message], theirs: List[Message]) -> bool:
    """两份消息序列的 ``message_id`` 序列是否完全一致（用于幂等短路）。"""
    return [m.message_id for m in ours] == [m.message_id for m in theirs]


def _decode_messages(raw: Any, memory_id: str) -> List[Message]:
    """安全解码消息列表：损坏条目跳过并告警，绝不让整段历史加载失败。

    此前用 Message.from_dict 直接解码 —— Mongo 里一条未知 role 的脏消息
    会让整个会话 load 失败（返回 []），用户视角就是"对话失忆"。
    """
    if not isinstance(raw, list):
        return []
    messages: List[Message] = []
    skipped = 0
    for item in raw:
        message = Message.from_dict_safe(item)
        if message is None:
            skipped += 1
            continue
        messages.append(message)
    if skipped:
        logger.warning("会话 %s 有 %d 条损坏消息被跳过", memory_id, skipped)
    return messages


class ConversationStore(ABC):
    """会话消息存储（带每会话写锁、容量上限、revision / CAS 语义）。

    B4 契约：
      * ``load``：读最近 limit 条（兼容旧调用方）；
      * ``load_with_revision``：读消息 + 当前 ``revision``（缺失时 0）；
      * ``save``：按 ``message_id`` 合并后写入（覆盖式保存改为"不丢消息的
        幂等合并"），返回 :class:`SaveResult`；CAS 冲突时重读最新版本再
        合并重试，最多 ``_CAS_MAX_ATTEMPTS`` 次；
      * ``append``：追加一条（同 ``message_id`` 幂等，不重复写）。

    子类最少实现 ``load`` / ``_save_locked`` / ``clear`` / ``close`` 即可
    工作（``load_with_revision`` 退回 ``(load, 0)``，``_write_cas`` 退回
    无条件写）；需要真实 revision / CAS 的实现覆写 ``load_with_revision``
    与 ``_write_cas``。
    """

    _CAS_MAX_ATTEMPTS = 3
    # 冲突重试耗尽时：True → 抛 ConcurrentWriteConflict；False → 返回未持久化结果
    _raise_on_conflict = True

    def __init__(self, max_messages: int = 200) -> None:
        self.max_messages = max(1, int(max_messages))
        self._write_locks: Dict[str, asyncio.Lock] = {}

    def _write_lock(self, memory_id: str) -> asyncio.Lock:
        """同一 memory_id 的写操作串行化（仅进程内）。

        跨实例顺序由数据库 revision / CAS 保证（B4）；这里只消除同进程
        并发请求之间的无谓冲突。
        """
        lock = self._write_locks.get(memory_id)
        if lock is None:
            lock = asyncio.Lock()
            self._write_locks[memory_id] = lock
        return lock

    def _trim(self, messages: List[Message]) -> List[Message]:
        if len(messages) > self.max_messages:
            return messages[-self.max_messages :]
        return messages

    @abstractmethod
    async def load(self, memory_id: str, limit: int = 20) -> List[Message]:
        """读取会话最近 limit 条消息（按时间正序）"""

    @abstractmethod
    async def _save_locked(self, memory_id: str, messages: List[Message]) -> None:
        """实际写盘（调用方已持有该会话的写锁；旧契约，无条件写）"""

    @abstractmethod
    async def clear(self, memory_id: str) -> None:
        """清空会话"""

    @abstractmethod
    async def close(self) -> None:
        """释放资源"""

    async def load_with_revision(
        self, memory_id: str, limit: int = 20
    ) -> Tuple[List[Message], int]:
        """读取会话最近 limit 条消息及其 revision（默认实现无版本，返回 0）。"""
        return await self.load(memory_id, limit=limit), 0

    async def _write_cas(
        self, memory_id: str, messages: List[Message], expected_revision: int
    ) -> bool:
        """条件写入：仅当当前 revision == expected_revision 时写入并返回 True。

        默认实现退化为无条件写（无 CAS 能力的存储）；Mongo / InMemory / File
        覆写为真正的比较写入。
        """
        await self._save_locked(memory_id, messages)
        return True

    async def save(self, memory_id: str, messages: List[Message]) -> SaveResult:
        """保存会话消息（按 message_id 合并、分配序号、截断到 max_messages）。

        返回 :class:`SaveResult` 告知调用方本次消息是否已持久化。
        """
        async with self._write_lock(memory_id):
            return await self._save_with_cas(memory_id, list(messages))

    async def append(self, memory_id: str, message: Message) -> SaveResult:
        """追加一条消息（同 message_id 幂等：已在库里则不重复写）。"""
        return await self.save(memory_id, [message])

    async def _save_with_cas(
        self, memory_id: str, messages: List[Message]
    ) -> SaveResult:
        last_revision = 0
        for _attempt in range(self._CAS_MAX_ATTEMPTS):
            current, revision = await self.load_with_revision(
                memory_id, limit=10_000
            )
            last_revision = revision
            merged = _merge_messages(messages, current)
            if _same_identity(merged, current):
                # 重放：库里已有完全相同的消息身份序列 → 不写入、revision 不变
                return SaveResult(persisted=True, revision=revision)
            merged = self._trim(_assign_sequences(merged))
            if await self._write_cas(memory_id, merged, revision):
                return SaveResult(persisted=True, revision=revision + 1)
        if self._raise_on_conflict:
            raise ConcurrentWriteConflict(
                f"会话 {memory_id} 并发写冲突（重试 {self._CAS_MAX_ATTEMPTS} 次耗尽）"
            )
        logger.warning(
            "会话 %s 并发写冲突，本次消息未持久化（重试 %s 次耗尽）",
            memory_id,
            self._CAS_MAX_ATTEMPTS,
        )
        return SaveResult(
            persisted=False,
            revision=last_revision,
            conflict=True,
            reason="concurrent_write_conflict",
        )


class InMemoryConversationStore(ConversationStore):
    """内存实现（测试用），带 revision / CAS 语义。"""

    def __init__(self, max_messages: int = 200) -> None:
        super().__init__(max_messages)
        self._data: Dict[str, Tuple[List[Message], int]] = {}
        self._lock = threading.Lock()

    async def load_with_revision(
        self, memory_id: str, limit: int = 20
    ) -> Tuple[List[Message], int]:
        with self._lock:
            entry = self._data.get(memory_id)
            if entry is None:
                return [], 0
            messages, revision = entry
            return list(messages)[-limit:], revision

    async def load(self, memory_id: str, limit: int = 20) -> List[Message]:
        messages, _ = await self.load_with_revision(memory_id, limit=limit)
        return messages

    async def _write_cas(
        self, memory_id: str, messages: List[Message], expected_revision: int
    ) -> bool:
        with self._lock:
            entry = self._data.get(memory_id)
            current_revision = entry[1] if entry else 0
            if current_revision != expected_revision:
                return False
            self._data[memory_id] = (list(messages), current_revision + 1)
            return True

    async def _save_locked(self, memory_id: str, messages: List[Message]) -> None:
        with self._lock:
            entry = self._data.get(memory_id)
            current_revision = entry[1] if entry else 0
            self._data[memory_id] = (list(messages), current_revision + 1)

    async def clear(self, memory_id: str) -> None:
        with self._lock:
            self._data.pop(memory_id, None)

    async def close(self) -> None:
        return None


class MongoConversationStore(ConversationStore):
    """MongoDB 实现（生产用，与 Java 版同库同集合）。

    strict 模式（Phase 5 / P1-01）：
        读写失败抛 ``RepositoryUnavailable`` —— 存储故障绝不能伪装成
        "新会话/空历史"。production 组合根必须 strict 且**不包** Resilient
        降级（本地文件不是多副本共享会话的合法故障转移目标）。

    并发写保护（CAS，B4 修订）：
        文档带 ``version`` 字段，写用条件更新（``{"memoryId": key,
        "version": expected}`` 匹配才写，成功后 ``version + 1``）。
        版本不匹配 = 另一个实例刚写过 → 由基类重读它的内容、按
        ``message_id`` 合并后以新版本重试，最多 3 次；耗尽后 strict 抛
        ``ConcurrentWriteConflict``，非 strict 返回
        ``SaveResult(persisted=False, conflict=True)``（放弃而不是覆盖 ——
        覆盖会丢对方刚写的消息）。
    """

    def __init__(
        self,
        uri: str,
        database: str = "chat_memory_db",
        collection: str = "chat_messages",
        max_messages: int = 200,
        *,
        strict: bool = False,
    ) -> None:
        super().__init__(max_messages)
        self._uri = uri
        self._database = database
        self._collection = collection
        self._strict = bool(strict)
        self._raise_on_conflict = self._strict
        self._client = None

    def _db(self):
        if self._client is None:
            from pymongo import MongoClient

            self._client = MongoClient(self._client_uri(), serverSelectionTimeoutMS=3000)
        return self._client[self._database][self._collection]

    def _client_uri(self) -> str:
        return self._uri

    def _fail(self, action: str, memory_id: str, exc: Exception) -> Optional[Exception]:
        """把底层异常翻译成分类异常（strict 抛出；非 strict 仅留痕）。"""
        wrapped = RepositoryUnavailable(f"会话存储不可用（{action}）: {exc}")
        if self._strict:
            return wrapped
        logger.warning("会话 %s %s失败：%s", memory_id, action, exc)
        return None

    async def ping(self) -> None:
        """有界存活探测（serverSelectionTimeoutMS 已限 3s）。失败抛分类异常。"""
        try:
            await get_bounded_io().run(
                self._db().database.client.admin.command, "ping"
            )
        except Exception as exc:
            raise RepositoryUnavailable(f"会话存储不可用（ping）: {exc}") from exc

    async def load_with_revision(
        self, memory_id: str, limit: int = 20
    ) -> Tuple[List[Message], int]:
        key = str(memory_id)
        try:
            doc = await get_bounded_io().run(
                self._db().find_one, {"memoryId": key}
            )
        except Exception as exc:
            failure = self._fail("读取", memory_id, exc)
            if failure is not None:
                raise failure from exc
            return [], 0
        if not doc:
            return [], 0
        try:
            raw = json.loads(doc.get("content") or "[]")
        except json.JSONDecodeError:
            logger.warning("会话 %s 的 content 不是合法 JSON，按空历史处理", memory_id)
            return [], 0
        version = int(doc.get("version") or 0)
        return _decode_messages(raw, key)[-limit:], version

    async def load(self, memory_id: str, limit: int = 20) -> List[Message]:
        messages, _ = await self.load_with_revision(memory_id, limit=limit)
        return messages

    async def _write_cas(
        self, memory_id: str, messages: List[Message], expected_revision: int
    ) -> bool:
        key = str(memory_id)
        payload = json.dumps(
            [m.to_dict() for m in messages], ensure_ascii=False, default=str
        )
        try:
            return await get_bounded_io().run(
                self._write_cas_sync, key, payload, expected_revision
            )
        except Exception as exc:
            failure = self._fail("写入", memory_id, exc)
            if failure is not None:
                raise failure from exc
            return False

    def _write_cas_sync(self, key: str, payload: str, expected: int) -> bool:
        """条件更新（同步，调用方在线程里跑）。

        ``expected > 0``：直接带版本条件更新；不匹配即冲突。
        ``expected == 0``：文档可能尚不存在（首写）—— 先试 version=0
        条件更新，未命中再确认文档确实不存在才 upsert 首写；若文档已存在
        说明是并发首写冲突，返回 False 让基类重读合并。
        """
        collection = self._db()
        if expected > 0:
            result = collection.update_one(
                {"memoryId": key, "version": expected},
                {"$set": {"content": payload}, "$inc": {"version": 1}},
            )
            return result.matched_count == 1
        result = collection.update_one(
            {"memoryId": key, "version": 0},
            {"$set": {"content": payload}, "$inc": {"version": 1}},
        )
        if result.matched_count == 1:
            return True
        if collection.find_one({"memoryId": key}, {"version": 1}) is not None:
            return False
        inserted = collection.update_one(
            {"memoryId": key},
            {"$set": {"content": payload}, "$setOnInsert": {"version": 1}},
            upsert=True,
        )
        return inserted.matched_count == 1 or inserted.upserted_id is not None

    async def _save_locked(self, memory_id: str, messages: List[Message]) -> None:
        """无条件覆盖写（保留旧抽象契约；CAS 路径走 ``_write_cas``）。"""
        key = str(memory_id)
        payload = json.dumps(
            [m.to_dict() for m in messages], ensure_ascii=False, default=str
        )
        try:
            await get_bounded_io().run(self._save_unconditional, key, payload)
        except Exception as exc:
            failure = self._fail("写入", memory_id, exc)
            if failure is not None:
                raise failure from exc
            logger.warning("会话 %s 写入失败：%s", key, exc)

    def _save_unconditional(self, key: str, payload: str) -> None:
        self._db().update_one(
            {"memoryId": key},
            {"$set": {"content": payload}, "$setOnInsert": {"version": 1}},
            upsert=True,
        )

    async def clear(self, memory_id: str) -> None:
        try:
            await get_bounded_io().run(
                self._db().delete_one, {"memoryId": str(memory_id)}
            )
        except Exception as exc:
            failure = self._fail("清空", memory_id, exc)
            if failure is not None:
                raise failure from exc
            logger.warning("会话 %s 清空失败：%s", memory_id, exc)

    async def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


class FileConversationStore(ConversationStore):
    """文件实现（Mongo 不可用时的降级），带 revision / CAS 语义。

    文档格式：``{"revision": n, "messages": [...]}``；读取兼容旧格式
    （纯消息列表，revision 按 0 处理）。
    """

    def __init__(self, directory: str, max_messages: int = 200) -> None:
        super().__init__(max_messages)
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, memory_id: str) -> Path:
        safe = "".join(ch for ch in str(memory_id) if ch.isalnum() or ch in "-_")
        return self._dir / f"{safe or 'default'}.json"

    def _read_doc(self, path: Path, memory_id: str) -> Tuple[List[Message], int]:
        if not path.exists():
            return [], 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return [], 0
        if isinstance(raw, dict):
            try:
                revision = int(raw.get("revision") or 0)
            except (TypeError, ValueError):
                revision = 0
            return _decode_messages(raw.get("messages"), memory_id), revision
        # 旧格式：纯消息列表（无 revision 字段）
        return _decode_messages(raw, memory_id), 0

    def _write_doc(self, path: Path, messages: List[Message], revision: int) -> None:
        payload = json.dumps(
            {"revision": revision, "messages": [m.to_dict() for m in messages]},
            ensure_ascii=False,
            default=str,
        )
        # 先写临时文件再原子替换：进程崩溃不会留下写坏的 JSON
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, path)

    async def load_with_revision(
        self, memory_id: str, limit: int = 20
    ) -> Tuple[List[Message], int]:
        path = self._path(memory_id)
        with self._lock:
            messages, revision = self._read_doc(path, memory_id)
        return messages[-limit:], revision

    async def load(self, memory_id: str, limit: int = 20) -> List[Message]:
        messages, _ = await self.load_with_revision(memory_id, limit=limit)
        return messages

    async def _write_cas(
        self, memory_id: str, messages: List[Message], expected_revision: int
    ) -> bool:
        path = self._path(memory_id)
        with self._lock:
            _, current_revision = self._read_doc(path, memory_id)
            if current_revision != expected_revision:
                return False
            self._write_doc(path, messages, current_revision + 1)
            return True

    async def _save_locked(self, memory_id: str, messages: List[Message]) -> None:
        path = self._path(memory_id)
        with self._lock:
            _, current_revision = self._read_doc(path, memory_id)
            self._write_doc(path, messages, current_revision + 1)

    async def clear(self, memory_id: str) -> None:
        path = self._path(memory_id)
        if path.exists():
            path.unlink()

    async def close(self) -> None:
        return None


class ResilientConversationStore(ConversationStore):
    """带降级的存储：主存储失败时自动切到备用实现。

    保证"MongoDB 挂了会话仍然可用"，只是不持久化到 Mongo。
    降级不是永久的：超过冷却期（默认 30s）后会重试主存储，
    成功即回归 —— 避免一次抖动导致整个生命周期都绕过主存储。
    """

    def __init__(
        self,
        primary: ConversationStore,
        fallback: ConversationStore,
        recovery_cooldown: float = 30.0,
    ) -> None:
        super().__init__()
        self.primary = primary
        self.fallback = fallback
        self.recovery_cooldown = max(0.0, float(recovery_cooldown))
        self.degraded = False
        self._degraded_at: Optional[float] = None

    async def _try_primary(self, method: str, *args: Any) -> Any:
        result = getattr(self.primary, method)(*args)
        if hasattr(result, "__await__"):
            result = await result
        return result

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if not self.degraded:
            try:
                return await self._try_primary(method, *args)
            except Exception:
                self.degraded = True
                self._degraded_at = time.monotonic()
                logger.warning("主存储失败，降级到备用存储（%s）", method)
        else:
            # 冷却期过后尝试回归主存储
            elapsed = time.monotonic() - (self._degraded_at or 0.0)
            if elapsed >= self.recovery_cooldown:
                try:
                    result = await self._try_primary(method, *args)
                    self.degraded = False
                    self._degraded_at = None
                    logger.info("主存储恢复，结束降级（%s）", method)
                    return result
                except Exception:
                    self._degraded_at = time.monotonic()  # 重置冷却期
        result = getattr(self.fallback, method)(*args, **kwargs)
        if hasattr(result, "__await__"):
            result = await result
        return result

    async def load(self, memory_id: str, limit: int = 20) -> List[Message]:
        return await self._call("load", memory_id, limit)

    async def load_with_revision(
        self, memory_id: str, limit: int = 20
    ) -> Tuple[List[Message], int]:
        return await self._call("load_with_revision", memory_id, limit)

    async def save(self, memory_id: str, messages: List[Message]) -> SaveResult:
        return await self._call("save", memory_id, messages)

    async def _save_locked(self, memory_id: str, messages: List[Message]) -> None:
        # Resilient 覆写了 save/append（写锁由下游实现持有），
        # 本方法仅为满足抽象契约；万一被直接调用则走降级委托
        await self._call("save", memory_id, messages)

    async def append(self, memory_id: str, message: Message) -> SaveResult:
        return await self._call("append", memory_id, message)

    async def clear(self, memory_id: str) -> None:
        await self._call("clear", memory_id)

    async def close(self) -> None:
        await self.primary.close()
        await self.fallback.close()
