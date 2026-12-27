"""画像删除任务 / tombstone —— B5（“忘记我”的明确完成态）。

合规要求（《主体Agent生产化架构最终整改方案》Phase 2.3 第 4 条）：

  * 删除**开始前**落 tombstone（PENDING）—— 删除期间注入与抽取一律
    fail-closed，禁止旧 MySQL / 向量事实再次被注入或被写回；
  * MySQL 删除成功 ≠ 删除完成：必须等向量删除确认成功才置 COMPLETED；
  * Milvus 删除失败时 tombstone 保持 FAILED（可观测、可重试），绝不只在
    日志里 warning 后就宣称删除完成；
  * 状态机：
    PENDING → MYSQL_DELETED → COMPLETED（vector_store 为 None 或删除确认成功）
                            → FAILED（向量删除失败；再次 forget 可重试）
    PENDING / MYSQL_DELETED / FAILED 都视为 active（禁止注入与抽取）。
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "COMPLETED",
    "FAILED",
    "MYSQL_DELETED",
    "PENDING",
    "ForgetResult",
    "InMemoryProfileTombstoneStore",
    "MySQLProfileTombstoneStore",
    "ProfileTombstoneStore",
]

PENDING = "PENDING"
MYSQL_DELETED = "MYSQL_DELETED"
COMPLETED = "COMPLETED"
FAILED = "FAILED"

_UPDATABLE = frozenset(
    {"status", "mysql_removed", "vector_removed", "attempts", "last_error"}
)


@dataclass(frozen=True)
class ForgetResult:
    """一次画像删除任务的当前状态。"""

    user_key: str
    status: str = PENDING
    mysql_removed: int = 0
    vector_removed: int = 0
    attempts: int = 0
    last_error: str = ""

    @property
    def completed(self) -> bool:
        return self.status == COMPLETED

    @property
    def active(self) -> bool:
        """删除进行中或失败未清理完 —— 注入与抽取必须拒绝。"""
        return not self.completed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "user_key": self.user_key,
            "status": self.status,
            "mysql_removed": self.mysql_removed,
            "vector_removed": self.vector_removed,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "completed": self.completed,
        }


class ProfileTombstoneStore(ABC):
    """删除任务状态存储（内存 / MySQL 实现）。"""

    @abstractmethod
    def ensure(self, user_key: str) -> ForgetResult:
        """取当前状态；不存在则创建 PENDING tombstone。"""

    @abstractmethod
    def get(self, user_key: str) -> Optional[ForgetResult]:
        """取当前状态；不存在返回 None。"""

    @abstractmethod
    def update(self, user_key: str, **changes: Any) -> ForgetResult:
        """更新状态字段（仅白名单字段），返回最新状态。"""

    @abstractmethod
    def list_pending(self) -> List[ForgetResult]:
        """列出所有未完成（active）的删除任务，供重试 / 巡检。"""

    def is_active(self, user_key: str) -> bool:
        result = self.get(user_key)
        return bool(result and result.active)


class InMemoryProfileTombstoneStore(ProfileTombstoneStore):
    """内存实现（测试 / 单机降级）。"""

    def __init__(self) -> None:
        self._rows: Dict[str, ForgetResult] = {}
        self._lock = threading.Lock()

    def ensure(self, user_key: str) -> ForgetResult:
        key = str(user_key)
        with self._lock:
            row = self._rows.get(key)
            if row is None:
                row = ForgetResult(user_key=key, status=PENDING)
                self._rows[key] = row
            return row

    def get(self, user_key: str) -> Optional[ForgetResult]:
        with self._lock:
            return self._rows.get(str(user_key))

    def update(self, user_key: str, **changes: Any) -> ForgetResult:
        key = str(user_key)
        with self._lock:
            current = self._rows.get(key) or ForgetResult(user_key=key, status=PENDING)
            allowed = {k: v for k, v in changes.items() if k in _UPDATABLE}
            updated = replace(current, **allowed)
            self._rows[key] = updated
            return updated

    def list_pending(self) -> List[ForgetResult]:
        with self._lock:
            return [r for r in self._rows.values() if r.active]


class MySQLProfileTombstoneStore(ProfileTombstoneStore):
    """MySQL 实现（多实例共享、重启后仍可重试未完成删除）。"""

    def __init__(
        self, host: str, port: int, user: str, password: str, database: str
    ) -> None:
        self._config = {
            "host": host,
            "port": port,
            "user": user,
            "password": password,
            "database": database,
        }
        self._lock = threading.Lock()
        self.ensure_table()

    def _connect(self):
        import mysql.connector

        return mysql.connector.connect(**self._config)

    def ensure_table(self) -> None:
        conn = self._connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS profile_delete_tombstone (
                    user_key VARCHAR(16) NOT NULL PRIMARY KEY,
                    status VARCHAR(24) NOT NULL,
                    mysql_removed INT NOT NULL DEFAULT 0,
                    vector_removed INT NOT NULL DEFAULT 0,
                    attempts INT NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL,
                    created_at DATETIME NOT NULL,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                        ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )
            conn.commit()
            cursor.close()
        finally:
            conn.close()

    def ensure(self, user_key: str) -> ForgetResult:
        key = str(user_key)
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT IGNORE INTO profile_delete_tombstone "
                    "(user_key, status, created_at) VALUES (%s, %s, %s)",
                    (key, PENDING, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                )
                conn.commit()
                cursor.close()
            finally:
                conn.close()
        return self.get(key) or ForgetResult(user_key=key, status=PENDING)

    def get(self, user_key: str) -> Optional[ForgetResult]:
        try:
            conn = self._connect()
        except Exception as exc:
            logger.warning("画像 tombstone 读取失败：%s", exc)
            return None
        try:
            cursor = conn.cursor(dictionary=True)
            cursor.execute(
                "SELECT user_key, status, mysql_removed, vector_removed, attempts, last_error "
                "FROM profile_delete_tombstone WHERE user_key=%s LIMIT 1",
                (str(user_key),),
            )
            row = cursor.fetchone()
            cursor.close()
            return ForgetResult(**row) if row else None
        finally:
            conn.close()

    def update(self, user_key: str, **changes: Any) -> ForgetResult:
        key = str(user_key)
        allowed = {k: v for k, v in changes.items() if k in _UPDATABLE}
        if allowed:
            with self._lock:
                conn = self._connect()
                try:
                    cursor = conn.cursor()
                    fields = ", ".join(f"{name}=%s" for name in allowed)
                    cursor.execute(
                        f"UPDATE profile_delete_tombstone SET {fields} WHERE user_key=%s",
                        (*allowed.values(), key),
                    )
                    conn.commit()
                    cursor.close()
                finally:
                    conn.close()
        return self.get(key) or ForgetResult(user_key=key, status=PENDING)

    def list_pending(self) -> List[ForgetResult]:
        try:
            conn = self._connect()
        except Exception as exc:
            logger.warning("画像 tombstone 巡检失败：%s", exc)
            return []
        try:
            cursor = conn.cursor(dictionary=True)
            cursor.execute(
                "SELECT user_key, status, mysql_removed, vector_removed, attempts, last_error "
                "FROM profile_delete_tombstone WHERE status <> %s",
                (COMPLETED,),
            )
            rows = cursor.fetchall()
            cursor.close()
            return [ForgetResult(**row) for row in rows]
        finally:
            conn.close()
