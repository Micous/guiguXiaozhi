"""画像可信身份 —— B5（服务端绑定 + HMAC 派生 + 请求级 contextvar）。

安全红线（《主体Agent生产化架构最终整改方案》Phase 2.3 第 2/3 条）：

  * **画像身份绝不由用户输入或历史文本决定**：不再从聊天内容里找身份证号
    检索画像；只有服务端已验证的 ``subject_id``（来自 Bearer token /
    Principal）与服务端维护的患者绑定关系，才能解析出 ``patient_ref``；
  * 没有服务端绑定 key 时 **fail-closed**：返回空 key → 不注入、不抽取、
    也不写入画像；
  * ``user_key`` 由服务端密钥 HMAC-SHA256 派生（见 ``profile/store.py``），
    禁止裸身份证号或裸 SHA-256 作为跨存储关联标识。

``profile_key_scope`` 用 contextvar 把本次请求的可信 key 传给引擎与收尾
阶段（与审批上下文 ``set_approval_context`` 同一风格）；``asyncio.create_task``
会继承当前 task 的 context，因此画像抽取后台任务也能拿到同一份可信 key。
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator, Optional

from xiaozhi.profile.store import ProfileDisabledError, derive_user_key

logger = logging.getLogger(__name__)

__all__ = [
    "InMemoryProfileBinding",
    "MySQLProfileBinding",
    "ProfileKeyResolver",
    "current_profile_key",
    "profile_key_scope",
    "reset_profile_key",
    "set_profile_key",
]

_profile_key: ContextVar[str] = ContextVar("xiaozhi_profile_key", default="")


def current_profile_key() -> str:
    """读本次请求的可信 profile key；未设置时返回空串（fail-closed）。"""
    return _profile_key.get() or ""


def set_profile_key(key: Optional[str]) -> Token:
    """设置请求级可信 profile key，返回用于 ``reset_profile_key`` 的 token。"""
    return _profile_key.set(str(key or ""))


def reset_profile_key(token: Token) -> None:
    """恢复请求前的 profile key（与 ``set_profile_key`` 配对）。"""
    _profile_key.reset(token)


@contextmanager
def profile_key_scope(key: Optional[str]) -> Iterator[str]:
    """在请求作用域内绑定可信 profile key，退出时恢复原值。"""
    resolved = str(key or "")
    token = set_profile_key(resolved)
    try:
        yield resolved
    finally:
        reset_profile_key(token)


@dataclass(frozen=True)
class ProfileBindingRecord:
    """服务端维护的主体 → 患者绑定关系（不由客户端自报）。"""

    subject_id: str
    patient_ref: str
    created_at: str


class ProfileKeyResolver(ABC):
    """服务端可信绑定解析接口。"""

    @abstractmethod
    def resolve(self, subject_id: str) -> Optional[str]:
        """返回服务端已验证主体绑定的患者标识；未绑定返回 None。"""

    def trusted_key_for(self, subject_id: str, *, secret: Optional[str] = None) -> str:
        """解析并 HMAC 派生 user_key；无绑定 / 无密钥一律返回空串。"""
        ref = self.resolve(subject_id)
        if not ref:
            return ""
        try:
            return derive_user_key(ref, secret=secret)
        except ProfileDisabledError as exc:
            logger.warning("画像可信 key 派生失败（fail-closed）：%s", exc)
            return ""


class InMemoryProfileBinding(ProfileKeyResolver):
    """内存绑定表（测试 / 本地演示用；默认无任何绑定 = fail-closed）。"""

    def __init__(self) -> None:
        self._rows: dict = {}
        self._lock = threading.Lock()

    def bind(self, subject_id: str, patient_ref: str) -> None:
        """由服务端（运维/注册流程）登记绑定关系。"""
        if not subject_id or not patient_ref:
            return
        with self._lock:
            self._rows[str(subject_id)] = ProfileBindingRecord(
                subject_id=str(subject_id),
                patient_ref=str(patient_ref),
                created_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
            )

    def unbind(self, subject_id: str) -> bool:
        with self._lock:
            return self._rows.pop(str(subject_id), None) is not None

    def resolve(self, subject_id: str) -> Optional[str]:
        with self._lock:
            row = self._rows.get(str(subject_id))
            return row.patient_ref if row else None


class MySQLProfileBinding(ProfileKeyResolver):
    """MySQL 绑定表（多实例共享，重启不丢）。

    绑定关系只能由服务端管理接口写入；``/xiaozhi/chat`` 的客户端请求体
    永远不能提供 ``patient_ref`` 或 ``user_key``。
    """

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
                "CREATE TABLE IF NOT EXISTS user_profile_binding ("
                "  subject_id VARCHAR(64) NOT NULL PRIMARY KEY,"
                "  patient_ref VARCHAR(128) NOT NULL,"
                "  created_at DATETIME NOT NULL,"
                "  INDEX idx_patient (patient_ref)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            )
            conn.commit()
            cursor.close()
        finally:
            conn.close()

    def bind(self, subject_id: str, patient_ref: str) -> None:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT INTO user_profile_binding (subject_id, patient_ref, created_at) "
                    "VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE patient_ref=VALUES(patient_ref)",
                    (
                        str(subject_id),
                        str(patient_ref),
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    ),
                )
                conn.commit()
                cursor.close()
            finally:
                conn.close()

    def resolve(self, subject_id: str) -> Optional[str]:
        try:
            conn = self._connect()
        except Exception as exc:
            logger.warning("画像绑定表连接失败（fail-closed）：%s", exc)
            return None
        try:
            cursor = conn.cursor(dictionary=True)
            cursor.execute(
                "SELECT patient_ref FROM user_profile_binding WHERE subject_id=%s LIMIT 1",
                (str(subject_id),),
            )
            row = cursor.fetchone()
            cursor.close()
            return str(row["patient_ref"]) if row and row.get("patient_ref") else None
        except Exception as exc:
            logger.warning("画像绑定查询失败（fail-closed）：%s", exc)
            return None
        finally:
            conn.close()
