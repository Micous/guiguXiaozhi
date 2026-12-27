"""画像服务编排 —— B5（可信身份 / 受控抽取 / 删除 tombstone）。

  maybe_extract()  请求收口后由 ``ProfileTaskManager`` 受控调度 ——
                   仅对服务端已验证的可信 profile_key 抽取（fail-closed）；
                   抽取水位持久化在 ``profile_extract_state``，重启不重复抽；
                   删除 tombstone active 期间不抽取、不写回；
                   失败记录指标与日志，绝不影响主对话。
  forget()         "忘记我"：先落 tombstone（PENDING），再删 MySQL 与向量；
                   只有向量确认删除成功才置 COMPLETED；失败保持 FAILED
                   且抛 ``ProfileForgetIncompleteError``，可重试。
  forget_status() / retry_forget()
                   删除任务可观测与重试入口。

调用方（application.py）只在 `profile_enabled=true` 时构造本服务；
开关关闭时 engine 收不到任何画像组件，行为与一期完全一致（红线）。
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional, Sequence

from xiaozhi.profile.extractor import ProfileExtractor
from xiaozhi.profile.identity import current_profile_key
from xiaozhi.profile.store import FactCipher, ProfileRepository
from xiaozhi.profile.tombstone import (
    COMPLETED,
    FAILED,
    MYSQL_DELETED,
    PENDING,
    ForgetResult,
    InMemoryProfileTombstoneStore,
    ProfileTombstoneStore,
)
from xiaozhi.profile.vector import FUZZY_FACT_KEYS, ProfileVectorStore

logger = logging.getLogger(__name__)

__all__ = ["ProfileForgetIncompleteError", "ProfileService"]


class ProfileForgetIncompleteError(RuntimeError):
    """画像删除未全部完成（向量删除失败或仍在进行），不能宣称删除成功。"""

    def __init__(self, result: ForgetResult) -> None:
        self.result = result
        super().__init__(
            f"画像删除未完成：status={result.status} last_error={result.last_error}"
        )


class ProfileService:
    def __init__(
        self,
        repository: ProfileRepository,
        cipher: FactCipher,
        llm_fn=None,
        vector_store: Optional[ProfileVectorStore] = None,
        *,
        extract_interval_turns: int = 6,
        tombstone: Optional[ProfileTombstoneStore] = None,
        metrics: Any = None,
    ) -> None:
        self.repository = repository
        self.cipher = cipher
        self.vector_store = vector_store
        self.extract_interval_turns = max(1, extract_interval_turns)
        self.tombstone: ProfileTombstoneStore = (
            tombstone if tombstone is not None else InMemoryProfileTombstoneStore()
        )
        self.metrics = metrics
        self._last_extracted_count: dict = {}  # 兼容旧字段；水位以 repository 为准
        self._llm_fn = llm_fn

    def _inc(self, name: str) -> None:
        if self.metrics is not None:
            self.metrics.inc(name)

    async def maybe_extract(
        self,
        user_input: str,
        messages: Sequence[Any],
        *,
        trace_id: str = "",
        profile_key: Optional[str] = None,
    ) -> int:
        """会话收口钩子：只对服务端可信 profile_key 抽取并入库，返回入库条数。"""
        try:
            key = str(profile_key or current_profile_key() or "")
            if not key:
                self._inc("profile_extract_blocked_total")
                return 0  # 无可信绑定 key → fail-closed（红线）
            if self.tombstone.is_active(key):
                self._inc("profile_extract_blocked_total")
                return 0  # 删除期间/失败未清理完 → 禁止写回旧事实

            total = len(messages)
            last = self.repository.get_extract_watermark(key) or self._last_extracted_count.get(key, 0)
            if total - last < self.extract_interval_turns:
                return 0  # 未到抽取节奏

            extractor = ProfileExtractor(llm_fn=self._llm_fn, trace_id=trace_id)
            facts = await extractor.extract(list(messages))
            # 抽取期间可能发生了删除：落库前再次检查 tombstone
            if self.tombstone.is_active(key):
                self._inc("profile_extract_blocked_total")
                return 0

            self._last_extracted_count[key] = total
            stored = 0
            for fact in facts:
                self.repository.upsert(key, fact, self.cipher)
                if self.vector_store is not None and fact.key in FUZZY_FACT_KEYS:
                    await self.vector_store.add(key, fact.key, fact.value)
                stored += 1
            # 水位持久化：即使本次没有候选事实也推进，避免每轮重复调 LLM
            self.repository.set_extract_watermark(key, total)
            logger.info(
                "画像更新：user_key=%s 新增 %s 条事实（%s 条候选）",
                key, stored, len(facts),
            )
            return stored
        except Exception as exc:  # 画像失败绝不影响主对话
            self._inc("profile_task_failed_total")
            logger.warning("画像抽取失败（忽略）：%s", exc)
            return 0

    async def forget_with_status(self, user_key: str) -> ForgetResult:
        """"忘记我"状态机：删除 MySQL + 向量，失败保持未完成并可重试。

        入口先落 PENDING tombstone（注入/抽取侧立即 fail-closed），MySQL
        删除成功后才尝试向量删除；向量删除确认成功才置 COMPLETED。
        """
        key = str(user_key or "")
        if not key:
            raise ValueError("缺少可信 user_key，拒绝删除画像")
        state = self.tombstone.ensure(key)
        state = self.tombstone.update(key, attempts=state.attempts + 1, last_error="")

        if state.status == PENDING:
            try:
                removed = self.repository.delete(key)
            except Exception as exc:
                # MySQL 未确认删除成功 → 保持 PENDING（active），下轮重试
                self.tombstone.update(
                    key, last_error=f"{type(exc).__name__}: {exc}"
                )
                self._inc("profile_forget_failed_total")
                logger.warning("画像 MySQL 删除失败，tombstone 保持 PENDING：%s", exc)
                return self.tombstone.get(key) or state
            state = self.tombstone.update(
                key, status=MYSQL_DELETED, mysql_removed=removed
            )

        try:
            if self.vector_store is None:
                vector_removed = 0  # 未配置向量库 = 无向量事实可删
            else:
                vector_removed = await self.vector_store.delete_user(key)
        except Exception as exc:
            state = self.tombstone.update(
                key, status=FAILED, last_error=f"{type(exc).__name__}: {exc}"
            )
            self._inc("profile_forget_failed_total")
            logger.warning(
                "画像向量删除失败，删除任务保持未完成：user_key=%s status=%s %s",
                key, state.status, exc,
            )
            return state

        state = self.tombstone.update(
            key,
            status=COMPLETED,
            vector_removed=vector_removed,
            last_error="",
        )
        self._inc("profile_forget_completed_total")
        logger.info(
            "画像已全部删除：user_key=%s（MySQL %s 条，向量 %s）",
            key, state.mysql_removed, state.vector_removed,
        )
        return state

    async def forget(self, user_key: str) -> int:
        """"忘记我"：删除 MySQL 画像 + 向量事实（合规要求，缺一不可）。

        向量未确认删除成功时抛 ``ProfileForgetIncompleteError``，绝不返回
        成功；调用方可通过 ``forget_status`` / ``retry_forget`` 追踪与重试。
        """
        result = await self.forget_with_status(user_key)
        if not result.completed:
            raise ProfileForgetIncompleteError(result)
        return result.mysql_removed

    def forget_status(self, user_key: str) -> Optional[ForgetResult]:
        """查询删除任务状态（含未完成原因与重试次数）。"""
        return self.tombstone.get(str(user_key))

    async def retry_forget(self, user_key: str) -> ForgetResult:
        """重试未完成的删除任务（复用同一 tombstone，不重复删 MySQL）。"""
        return await self.forget_with_status(user_key)
