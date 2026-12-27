"""B8 上下文服务 —— 统一 RAG / Profile / History 的注入契约、信任标签与预算。

方案 §3.1 职责表（ContextService）与 Phase 4.5：
  * **只负责**决定本轮上下文资料、来源/信任标签、预算分配与裁剪；
  * **不修改**会话持久化记录，不调用业务工具，不决定任务终态。

无跨请求状态：所有运行时依赖按每次 ``prepare()`` 传入，可被并发请求共享。
``EnginePhases._prepare_messages`` 保持同名委托壳，行为按调用现取。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional

from xiaozhi.core.event import DegradedEvent, Event, RetrievalEvent, TextResponseEvent
from xiaozhi.core.message import Message
from xiaozhi.memory.context_manifest import ContextBudgetError, ContextManifest, TrustLevel
from xiaozhi.reliability.tracing import trace_span
from xiaozhi.runtime.engine_helpers import _last_assistant_text
from xiaozhi.runtime.intent import should_inject_knowledge
from xiaozhi.runtime.response_gate import is_write_operation
from xiaozhi.security.medical_safety import BOUNDARY_PROMPT, assess_medical_safety

logger = logging.getLogger(__name__)

# 与 engine_phases.py 原名常量保持一致（委托壳仍导出该符号）
APPROVAL_PROMPT_NOTE = (
    "【审批说明】涉及创建或修改业务记录的操作（预约挂号、取消预约挂号等），"
    "系统会在你调用工具后**弹出确认窗**，由用户本人核对参数并点击确认，"
    "确认通过后操作才会真正执行。"
    "因此：1) 你只需要**如实调用工具**并填好参数，不要描述将要执行的动作；"
    "2) 不要让用户去点击任何按钮或自行确认——确认窗会自己弹出；"
    "3) 工具返回“需要确认”时，只需简短告知用户在确认窗口中核对即可。"
    "4) 信息齐全就直接调用工具；需要用户表态（科室存疑、日期待定等）就先停下询问，"
    "不要在同一轮里既询问又调用写工具——确认窗只在你已经确定参数时才弹。"
)

CONTEXT_BUDGET_REJECT_REPLY = "本次输入内容过长，已超出系统可处理的上下文预算，请精简后重试。"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ContextService:
    """无状态上下文组装协作者（可安全并发复用）。"""

    async def prepare(
        self,
        *,
        user_input: str,
        history: List[Message],
        trace_id: str,
        outcome: Dict[str, Any],
        system_prompt: str,
        retriever: Any,
        profile_injector: Any,
        context_assembler: Any,
        tool_registry: Any,
        metrics: Any,
        approval_enabled: bool,
    ) -> AsyncIterator[Event]:
        """检索知识 + 组装上下文；产出检索事件，结果写入 ``outcome``。"""
        # ---- 检索知识 ----
        # 操作类请求（预约/取消/查号源/查专家）不注入知识：
        # 实测注入后模型会把请求当成"知识题"直接答题，工具调用率从 5/5 掉到 0/5。
        knowledge = ""
        knowledge_meta: Dict[str, Any] = {"source": "rag", "timestamp": _utc_now()}
        last_assistant_text = _last_assistant_text(history)
        inject_knowledge = should_inject_knowledge(user_input, last_assistant_text)
        # 操作类请求：历史里的完成态回复会误导小模型跳过工具调用（B1 实测）
        operation_request = not inject_knowledge
        if retriever is not None and inject_knowledge:
            with trace_span("retrieval.search", trace_id=trace_id) as retrieval_span:
                hits = await retriever.retrieve(user_input, top_k=2)
                retrieval_span.set_attribute("hit_count", len(hits))
                retrieval_span.set_attribute("injected", True)
                if hits:
                    knowledge = "\n\n".join(h.text for h in hits)
                    hit_meta = [
                        {
                            "score": round(h.score, 5),
                            "heading_path": h.metadata.get("heading_path", ""),
                            "file_name": h.metadata.get("file_name", ""),
                            "document_version": h.metadata.get("document_version", ""),
                            "source": getattr(h, "source", "hybrid"),
                        }
                        for h in hits
                    ]
                    knowledge_meta["hits"] = hit_meta
                    knowledge_meta["version"] = str(
                        hit_meta[0].get("document_version") or ""
                    )
                    retrieval_span.set_attribute("hits", hit_meta)
                    # 结构化事件：此前检索步骤只进 trace，
                    # events 通道里看不到"知识是什么时候注入的"
                    yield RetrievalEvent(
                        trace_id=trace_id,
                        metadata={
                            "hit_count": len(hits),
                            "top_heading": hit_meta[0]["heading_path"],
                            "source": knowledge_meta["source"],
                            "document_version": knowledge_meta["version"],
                        },
                    )

        # ---- 组装上下文 ----
        with trace_span("context.assemble", trace_id=trace_id) as context_span:
            profile = ""
            profile_meta: Dict[str, Any] = {
                "source": "profile_binding",
                "timestamp": _utc_now(),
                "version": "fresh_180d",
            }
            if profile_injector is not None:
                profile = await profile_injector.build_segment(user_input, history)
                if profile:
                    context_span.set_attribute("profile_injected", True)

            # 审批闭环说明（Phase 2）：只来自服务端部署配置，属 System 级
            effective_system_prompt = system_prompt
            if approval_enabled:
                effective_system_prompt = f"{effective_system_prompt}\n\n{APPROVAL_PROMPT_NOTE}"
                context_span.set_attribute("approval_notice_injected", True)
            # Phase 7：医疗内容边界（服务端策略，属 System 级）
            safety = assess_medical_safety(user_input)
            if safety.boundary_prompt:
                effective_system_prompt = f"{effective_system_prompt}\n\n{BOUNDARY_PROMPT}"
                context_span.set_attribute("medical_boundary_injected", True)
                if metrics is not None:
                    metrics.inc("medical_boundary_prompt_total")

            tools = tool_registry.list_definitions()
            try:
                context = context_assembler.assemble(
                    effective_system_prompt,
                    user_input,
                    history,
                    knowledge=knowledge,
                    profile=profile,
                    tools=tools,
                    knowledge_meta=knowledge_meta,
                    profile_meta=profile_meta,
                )
            except ContextBudgetError as exc:
                # 方案 §4.3 / §4.6：超长用户输入**绝不静默截断**成另一种请求，
                # 明确拒绝并下发可读提示，不进入模型调用。
                logger.warning("上下文预算拒绝：trace=%s reason=%s", trace_id, exc)
                if metrics is not None:
                    metrics.inc("context_budget_exceeded_total")
                context_span.set_error("context_budget_exceeded")
                outcome["reject_message"] = CONTEXT_BUDGET_REJECT_REPLY
                outcome["messages"] = []
                outcome["tools"] = []
                outcome["known_tool_names"] = []
                outcome["operation_request"] = operation_request
                outcome["write_operation"] = False
                outcome["manifest"] = ContextManifest(budget=0)
                yield DegradedEvent(
                    trace_id=trace_id,
                    metadata={"component": "context", "reason": "budget_exceeded"},
                )
                yield TextResponseEvent(
                    trace_id=trace_id, metadata={"delta": CONTEXT_BUDGET_REJECT_REPLY}
                )
                return

            # 生产 ContextAssembler 一定带 manifest；测试替身可只提供 history/to_messages
            manifest: Optional[ContextManifest] = getattr(context, "manifest", None)
            total_tokens = int(getattr(context, "total_tokens", 0) or 0)
            context_span.set_attribute("history_kept", len(context.history))
            context_span.set_attribute("dropped_items", context.dropped_items)
            context_span.set_attribute("total_tokens", total_tokens)
            if manifest is not None:
                context_span.set_attribute("tool_schema_tokens", manifest.tool_schema_tokens)
                context_span.set_attribute("overhead_tokens", manifest.overhead_tokens)
                context_span.set_attribute("trim_reasons", manifest.trim_reasons())
                context_span.set_attribute("manifest_replay_key", manifest.replay_key())
                context_span.set_attribute(
                    "trust_levels", sorted({s.trust_level for s in manifest.sections})
                )
            context_span.set_attribute("operation_history_neutralized", operation_request)

        messages = context.to_messages(
            user_input, neutralize_history=operation_request
        )
        known_tool_names = [d.name for d in tools]
        outcome["messages"] = messages
        outcome["tools"] = tools
        outcome["known_tool_names"] = known_tool_names
        outcome["operation_request"] = operation_request
        outcome["manifest"] = manifest
        outcome["estimated_tokens"] = total_tokens
        # ---- Phase 4 写操作判定（Response Gate）----
        # 与 operation_request 的区别：只要"写"意图（预约/取消/退号/含身份证号），
        # 查询类（查号源/查专家）不进写模式 —— 读取类请求继续流式输出。
        outcome["write_operation"] = is_write_operation(user_input, last_assistant_text)
