"""B8 上下文信任级别与 ContextManifest —— 纯数据模型，无 I/O。

方案 Phase 4.1 / 4.4：
  * 每类上下文必须带 ``source / timestamp / trust_level``，任何非系统资料
    都不能升级成 System 级指令；
  * ``ContextManifest`` 逐段解释保留/裁剪原因、估算 token 与覆盖范围，
    同一快照 + 配置下可重复构建、可回放。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


class TrustLevel:
    """内容信任级别（闭集字符串常量）。"""

    SYSTEM = "system"                      # 唯一可定义模型行为边界的指令来源
    TOOL_SCHEMA = "tool_schema"            # 服务端工具契约定义（非业务数据）
    USER_INPUT = "untrusted_user"          # 当前用户输入
    BUSINESS_FACT = "business_fact"        # 已授权服务端查询的业务事实
    TOOL_RESULT = "untrusted_tool"         # 工具返回
    HISTORY = "untrusted_history"          # 历史对话
    PROFILE = "restricted_profile"         # 服务端绑定画像（受限资料）
    RAG = "untrusted_reference"            # RAG 知识参考
    HISTORY_SUMMARY = "untrusted_summary"  # 历史摘要（不可信历史材料）

    ALL = frozenset(
        {
            SYSTEM,
            TOOL_SCHEMA,
            USER_INPUT,
            BUSINESS_FACT,
            TOOL_RESULT,
            HISTORY,
            PROFILE,
            RAG,
            HISTORY_SUMMARY,
        }
    )


class ContextBudgetError(ValueError):
    """系统提示 + 当前输入 + 工具 schema + 协议开销已超预算。

    方案 §4.3 / §4.6：当前用户输入不可静默截断成另一种请求，
    必须由调用方明确拒绝或请求缩短。
    """


@dataclass(frozen=True)
class ContextSection:
    """一段上下文的来源、信任级别与预算决策记录。"""

    name: str
    source: str
    trust_level: str
    status: str = "kept"          # kept | trimmed | rejected
    reason: str = ""
    estimated_tokens: int = 0
    timestamp: str = ""
    version: str = ""
    covered_range: Optional[Tuple[int, int]] = None
    hits: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.trust_level not in TrustLevel.ALL:
            raise ValueError(f"未知上下文信任级别：{self.trust_level!r}")
        if self.status not in ("kept", "trimmed", "rejected"):
            raise ValueError(f"未知上下文裁剪状态：{self.status!r}")

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "name": self.name,
            "source": self.source,
            "trust_level": self.trust_level,
            "status": self.status,
            "reason": self.reason,
            "estimated_tokens": self.estimated_tokens,
        }
        if self.timestamp:
            out["timestamp"] = self.timestamp
        if self.version:
            out["version"] = self.version
        if self.covered_range is not None:
            out["covered_range"] = list(self.covered_range)
        if self.hits:
            out["hits"] = self.hits
        return out


@dataclass
class ContextManifest:
    """一次上下文组装的可解释清单。"""

    budget: int = 0
    sections: List[ContextSection] = field(default_factory=list)
    estimated_tokens: int = 0
    tool_schema_tokens: int = 0
    overhead_tokens: int = 0
    dropped_items: int = 0
    # 模型返回的真实 prompt_tokens（如可用），用于记录估算偏差
    actual_prompt_tokens: int = 0

    @property
    def token_deviation(self) -> int:
        """实际 prompt token 与估算值的偏差（实际为 0 时视为未观测）。"""
        if self.actual_prompt_tokens <= 0:
            return 0
        return self.actual_prompt_tokens - self.estimated_tokens

    def trim_reasons(self) -> List[str]:
        """按组装顺序返回所有裁剪原因，供 trace / 日志解释。"""
        return [
            f"{s.name}:{s.reason}"
            for s in self.sections
            if s.status != "kept" and s.reason
        ]

    def require_no_role_escalation(self) -> bool:
        """断言：只有 system_prompt 段可以带 SYSTEM 信任级别。"""
        system_sections = [
            s for s in self.sections if s.trust_level == TrustLevel.SYSTEM
        ]
        return len(system_sections) <= 1 and all(
            s.name == "system_prompt" for s in system_sections
        )

    def replay_key(self) -> str:
        """稳定可回放指纹：同快照 + 同配置下完全一致。"""
        payload = json.dumps(
            [s.to_dict() for s in self.sections],
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(
            f"{self.budget}|{self.estimated_tokens}|{payload}".encode("utf-8")
        ).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "budget": self.budget,
            "estimated_tokens": self.estimated_tokens,
            "tool_schema_tokens": self.tool_schema_tokens,
            "overhead_tokens": self.overhead_tokens,
            "dropped_items": self.dropped_items,
            "actual_prompt_tokens": self.actual_prompt_tokens,
            "token_deviation": self.token_deviation,
            "trim_reasons": self.trim_reasons(),
            "replay_key": self.replay_key(),
            "sections": [s.to_dict() for s in self.sections],
        }


def estimate_tool_schema_tokens(tools: Optional[Sequence[Any]]) -> int:
    """把工具定义序列化为 Ollama tools payload 后估算 token 成本。"""
    if not tools:
        return 0
    payloads = []
    for tool in tools:
        payload = getattr(tool, "to_tool_payload", None)
        if callable(payload):
            payloads.append(payload())
        elif isinstance(tool, dict):
            payloads.append(tool)
    if not payloads:
        return 0
    from xiaozhi.models.parser import estimate_tokens_approx

    return estimate_tokens_approx(json.dumps(payloads, ensure_ascii=False))
