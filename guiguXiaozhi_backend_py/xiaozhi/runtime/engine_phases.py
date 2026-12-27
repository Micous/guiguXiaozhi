"""engine 的三个执行阶段（上下文组装 / 模型回合 / 工具执行）—— E6 拆分。

以 mixin 形式供 AgentEngine 继承：方法通过 self 访问共享设施
（chat_model / metrics / retry_config…），事件实时 yield 给 run() 透传。
逻辑自 engine.py 原样平移，行为零变更。

B2：``_chat_turn`` → ``runtime/model_runner.py`` 的 ``ModelRunner``、
``_run_loop`` → ``runtime/loop_controller.py`` 的 ``LoopController``、
``_execute_tools`` → ``runtime/tool_coordinator.py`` 的 ``ToolCoordinator``；
B3-4：``_finalize_response_gate`` / ``_persist_and_extract`` / ``_finalize``
→ ``runtime/run_finalizer.py`` 的 ``RunFinalizer``；
B4：``_load_history`` 走 ``memory/service.py`` 的 ``MemoryService``（revision /
未完成 Turn 识别），落库经 ``MemoryService.persist_turn`` 确认持久化结果。
本文件只保留委托壳，其余阶段（短路收尾）仍按后续批次逐步迁移。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, AsyncIterator, Dict, List, Optional

if TYPE_CHECKING:  # 仅供类型标注，避免与 engine.py 循环导入
    from xiaozhi.runtime.engine import AgentEngineResultHolder
    from xiaozhi.runtime.run_context import RunContext

from xiaozhi.core.event import (
    DegradedEvent,
    Event,
    RetrievalEvent,
    TextResponseEvent,
    ToolExecuteEvent,
    ToolResultEvent,
)
from xiaozhi.core.message import Message, ToolCall
from xiaozhi.core.tool import ToolResult
from xiaozhi.memory.service import MemoryService
from xiaozhi.models.quality import booking_executed_in_history, corrective_prompt
from xiaozhi.ops.bounded_io import run_sync_io
from xiaozhi.reliability.resilience import degraded_reply
from xiaozhi.runtime.approval_execution import approved_operation_reply
from xiaozhi.runtime.engine_helpers import _last_assistant_text
from xiaozhi.reliability.tracing import trace_span
from xiaozhi.runtime.intent import GREETING_REPLY, should_inject_knowledge
from xiaozhi.runtime.task_tracker import ToolStartStatus
from xiaozhi.runtime.tool_cancellation import settle_cancelled_tool
from xiaozhi.runtime.write_tools import WRITE_TOOL_NAMES
from xiaozhi.runtime.response_gate import is_write_operation
from xiaozhi.runtime.state import TurnState
from xiaozhi.runtime.appointment_guard import DepartmentGuardVerdict
from xiaozhi.security.medical_safety import (
    BOUNDARY_PROMPT,
    SafetyVerdict,
    assess_medical_safety,
)
from xiaozhi.security.secure_executor import ToolCall as SecureToolCall
from xiaozhi.security.approval_service import ApprovalRejected, get_approval_context

logger = logging.getLogger(__name__)

# 带审批 token 却没有调用任何工具时，追加给模型的强制执行指令。
#
# 2026-11-11 第十轮事故：用户点了「确认执行」→ 前端换到一次性 token → 带 token
# 重发同一句。模型这一轮输出「请在确认窗口核对上述信息并确认预约。未确认前不会
# 进行实际挂号操作。」—— 既不是成功承诺（claim 不匹配），也不是叙述承诺
# （narrated 不匹配），**三个检测全部漏判** → 零工具调用收尾 → token 白拿、
# 预约**没有发生**，而用户看到的却是"请在确认窗口核对"（确认窗早就关了）。
#
# 关键：此时**用户已经确认过了**，模型再说"请确认"是把已完成的确认又推回去，
# 而操作并不会发生 —— 用户既没约上，也没被如实告知。
APPROVAL_EXECUTION_PROMPT = (
    "（系统要求）用户已经完成确认，本次请求必须**真正调用工具**完成这次操作。"
    "请不要再次要求用户确认，也不要复述预约信息或说明尚未挂号——"
    "调用成功后请把工具返回的结果如实转述给用户。"
)

# 审批闭环开启时追加给模型的说明。
#
# 2026-11-11 真实前端联调实测（用户报"预约挂号，没有审批弹窗"）：
# 模型说「好的，正在为您预约呼吸内科的号，请稍等片刻。…请确认无误后点击
# 确认按钮完成预约。」—— 同一轮**零工具调用**：
#   1. 它把"确认"当成**自己的事**，于是不真的调工具 → 写操作没进审批门控
#      → 后端不下发审批标记 → 前端没有确认弹窗 → 用户的挂号请求石沉大海；
#   2. 它编出一个**并不存在**的"确认按钮"（系统里的确认窗由前端渲染，
#      模型无从得知），用户照着找会落空。
#
# 告诉模型"确认窗由系统弹出、你只管调工具"，既消除幻觉指令，
# 又让它走真正的工具路径 → 审批门控才有机会生效。
APPROVAL_PROMPT_NOTE = (
    "【审批说明】涉及创建或修改业务记录的操作（预约挂号、取消预约挂号等），"
    "系统会在你调用工具后**弹出确认窗**，由用户本人核对参数并点击确认，"
    "确认通过后操作才会真正执行。"
    "因此：1) 你只需要**如实调用工具**并填好参数，不要描述将要执行的动作；"
    "2) 不要让用户去点击任何按钮或自行确认——确认窗会自己弹出；"
    "3) 工具返回“需要确认”时，只需简短告知用户在确认窗口中核对即可。"
    # 2026-11-11 第十轮事故：模型在同一轮里既问用户意见、又称"我这就预约"，
    # 紧接着真的调了工具 → 确认窗弹出。用户看到的观感是
    # "我还没回答'是否同意换成呼吸内科'，弹窗就先弹了"，
    # 而弹窗里的科室是**模型自己替他选的**。所以要明确二选一：
    "4) 信息齐全就直接调用工具；需要用户表态（科室存疑、日期待定等）就先停下询问，"
    "不要在同一轮里既询问又调用写工具——确认窗只在你已经确定参数时才弹。"
)


class EnginePhases:
    # ---------- 内部阶段（上下文/模型回合/工具执行）----------

    async def _short_circuit_medical_safety(
        self,
        verdict: SafetyVerdict,
        *,
        memory_id: str,
        history: List[Message],
        user_input: str,
        result: "AgentEngineResultHolder",
        trace_id: str,
        started: float,
        run_ctx: Optional["RunContext"] = None,
    ) -> AsyncIterator[Event]:
        """Phase 7：急症/越界请求的确定性收尾（不检索、不调模型、不调工具）。

        为什么必须短路而不是"提示模型按固定口径回答"：
          * 急救指引的措辞不能有一字之差（"建议就医"≠"立刻拨 120"）；
          * 越界请求一旦进入生成，7B 就一定会漏出诊断或用药结论
            （提示词约束在历史事故里被反复绕过）。

        落库仍走三段式（只有 user + assistant 两条）：固定话术必须进历史，
        否则下一轮用户说"刚才那个怎么办"时上下文是断的。
        """
        state = self._stamp_run_identity(
            self._new_turn_state(history, operation_request=False), run_ctx
        )
        state.set_final_reply(verdict.reply)
        result.text = verdict.reply

        self.metrics.inc(f"medical_{verdict.kind}_total")
        logger.warning(
            "医疗安全分流（未进模型）：trace=%s kind=%s rule=%s",
            trace_id,
            verdict.kind,
            verdict.rule_id,
        )
        with trace_span("medical.safety", trace_id=trace_id) as span:
            span.set_attribute("kind", verdict.kind)
            span.set_attribute("rule_id", verdict.rule_id)
            span.set_attribute("blocked", True)

        yield TextResponseEvent(
            trace_id=trace_id,
            metadata={"delta": verdict.reply, "medical_safety": verdict.to_metadata()},
        )

        async for _ev in self._persist_and_extract(
            memory_id=memory_id,
            history=history,
            user_input=user_input,
            state=state,
            result=result,
            trace_id=trace_id,
        ):
            yield _ev

        async for _ev in self._finalize(
            result=result, state=state, turns=0, trace_id=trace_id, started=started
        ):
            yield _ev

    async def _short_circuit_greeting(
        self,
        *,
        memory_id: str,
        history: List[Message],
        user_input: str,
        result: "AgentEngineResultHolder",
        trace_id: str,
        started: float,
        run_ctx: Optional["RunContext"] = None,
    ) -> AsyncIterator[Event]:
        """纯问候的确定性快路径：不检索、不调模型、不调工具，首句秒回。

        前端每次「开启新会话」都会 reload 并自动发一句"你好"（ChatWindow.vue
        的 onMounted → hello()）。这句话不含任何待办信息，但走完整 7B 生成要
        69s（本机 trace 9ef10dc2：llm.chat 69447ms，占整轮 99.8%），期间用户
        只看到一个空白气泡。寒暄文案不该交给概率生成。

        与医疗安全短路同样遵守三条：
          * 判定放在读历史之后、组装上下文之前，``model.calls == 0``；
          * 固定话术**必须落库**（三段式只有 user + assistant 两条），否则
            下一轮"刚才那个…"的上下文是断的；
          * 走 ``_finalize`` 收口指标与结束事件，trace 里留 ``greeting.fast_path``。
        """
        state = self._stamp_run_identity(
            self._new_turn_state(history, operation_request=False), run_ctx
        )
        state.set_final_reply(GREETING_REPLY)
        result.text = GREETING_REPLY

        self.metrics.inc("greeting_fast_path_total")
        logger.info("问候快路径（未进模型）：trace=%s", trace_id)
        with trace_span("greeting.fast_path", trace_id=trace_id) as span:
            span.set_attribute("fast_path", True)
            span.set_attribute("model_calls", 0)

        yield TextResponseEvent(trace_id=trace_id, metadata={"delta": GREETING_REPLY})

        async for _ev in self._persist_and_extract(
            memory_id=memory_id,
            history=history,
            user_input=user_input,
            state=state,
            result=result,
            trace_id=trace_id,
        ):
            yield _ev

        async for _ev in self._finalize(
            result=result, state=state, turns=0, trace_id=trace_id, started=started
        ):
            yield _ev

    async def _short_circuit_department_guard(
        self,
        verdict: DepartmentGuardVerdict,
        *,
        memory_id: str,
        history: List[Message],
        user_input: str,
        result: "AgentEngineResultHolder",
        trace_id: str,
        started: float,
        run_ctx: Optional["RunContext"] = None,
    ) -> AsyncIterator[Event]:
        """预约填单里的非法科室：不检索、不调模型、不调工具、不弹审批窗。

        与医疗安全/问候快路径同样三条纪律：``model.calls == 0``、固定话术
        照常落库、走 ``_finalize`` 收口。区别是这里拦的是"参数本身不成立"，
        必须在审批门控看到这次写操作**之前**收尾 —— 否则用户会为一个
        注定失败的预约点确认（2026-11-12 真机：内科 → 确认 → 43s 后被拒）。
        """
        state = self._stamp_run_identity(
            self._new_turn_state(history, operation_request=False), run_ctx
        )
        state.set_final_reply(verdict.reply)
        result.text = verdict.reply

        self.metrics.inc("appointment_department_guard_total")
        logger.info(
            "预约科室守卫（未进模型、未进审批）：trace=%s mentioned=%s",
            trace_id,
            verdict.mentioned,
        )
        with trace_span("appointment.department_guard", trace_id=trace_id) as span:
            span.set_attribute("mentioned", verdict.mentioned)
            span.set_attribute("model_calls", 0)

        yield TextResponseEvent(
            trace_id=trace_id,
            metadata={
                "delta": verdict.reply,
                "department_guard": {
                    "mentioned": verdict.mentioned,
                    "suggestions": list(verdict.suggestions),
                },
            },
        )

        async for _ev in self._persist_and_extract(
            memory_id=memory_id,
            history=history,
            user_input=user_input,
            state=state,
            result=result,
            trace_id=trace_id,
        ):
            yield _ev

        async for _ev in self._finalize(
            result=result, state=state, turns=0, trace_id=trace_id, started=started
        ):
            yield _ev

    async def _prepare_messages(
        self,
        *,
        user_input: str,
        history: List[Message],
        trace_id: str,
        outcome: Dict[str, Any],
    ) -> AsyncIterator[Event]:
        """检索知识 + 组装上下文（检索事件实时下发，结果写入 outcome）。"""
        # ---- 检索知识 ----
        # 操作类请求（预约/取消/查号源/查专家）不注入知识：
        # 实测注入后模型会把请求当成"知识题"直接答题，工具调用率从 5/5 掉到 0/5。
        #
        # 关键：判定必须**带上上下文**。2026-11-10 真实联调发现，
        # 助手问"是否需要我帮您预约？"，用户回"需要" —— 这两个字没有任何
        # 操作关键词，纯文本正则漏判 → 注入知识 + 历史不中性化 →
        # 模型直接照抄历史里的"预约成功啦"，工具一次都没调。
        knowledge = ""
        last_assistant_text = _last_assistant_text(history)
        inject_knowledge = should_inject_knowledge(user_input, last_assistant_text)
        # 操作类请求：历史里的完成态回复会误导小模型跳过工具调用（B1 实测）
        operation_request = not inject_knowledge
        if self.retriever is not None and inject_knowledge:
            with trace_span("retrieval.search", trace_id=trace_id) as retrieval_span:
                hits = await self.retriever.retrieve(user_input, top_k=2)
                retrieval_span.set_attribute("hit_count", len(hits))
                retrieval_span.set_attribute("injected", True)
                if hits:
                    knowledge = "\n\n".join(h.text for h in hits)
                    retrieval_span.set_attribute(
                        "hits",
                        [
                            {
                                "score": round(h.score, 5),
                                "heading_path": h.metadata.get("heading_path", ""),
                            }
                            for h in hits
                        ],
                    )
                    # 结构化事件：此前检索步骤只进 trace，
                    # events 通道里看不到"知识是什么时候注入的"
                    yield RetrievalEvent(
                        trace_id=trace_id,
                        metadata={
                            "hit_count": len(hits),
                            "top_heading": hits[0].metadata.get("heading_path", ""),
                        },
                    )

        # ---- 组装上下文 ----
        with trace_span("context.assemble", trace_id=trace_id) as context_span:
            # ---- 患者画像（P2-M4）：只在开关打开时非空；失败返回空串不阻断 ----
            profile = ""
            if getattr(self, "profile_injector", None) is not None:
                profile = await self.profile_injector.build_segment(user_input, history)
                if profile:
                    context_span.set_attribute("profile_injected", True)
            # ---- 审批闭环说明（Phase 2）----
            # 审批开启时，写操作会被系统拦下并弹出**确认窗**（前端渲染）。
            # 不告诉模型这件事，它就会自己编一个不存在的确认流程——
            # 2026-11-11 真实联调实测：模型输出"请确认无误后点击确认按钮完成预约"，
            # 而系统里根本没有那个按钮（用户照着找会落空），
            # 同时它把确认当成自己的事就**不会真的调工具** → 审批门控形同虚设。
            system_prompt = self.system_prompt
            if self._approval_enabled():
                system_prompt = f"{system_prompt}\n\n{APPROVAL_PROMPT_NOTE}"
                context_span.set_attribute("approval_notice_injected", True)
            # ---- Phase 7：医疗内容边界 ----
            # 非急症、非越界的正常医疗咨询（"气管炎要注意什么饮食"）照常交给模型，
            # 但必须约束口径：不许下诊断结论、不许推药、不许判断检查结果。
            # 纯办理类请求（预约/取消/查号源）不含医疗词 → 提示词零变化，
            # 保证既有工具调用行为不受影响。
            #
            # 这里重新判定一次（纯函数、无 IO）：宁可多算一次，也不让
            # _prepare_messages 的调用方必须记得传 verdict —— 漏传就是漏保护。
            safety = assess_medical_safety(user_input)
            if safety.boundary_prompt:
                system_prompt = f"{system_prompt}\n\n{BOUNDARY_PROMPT}"
                context_span.set_attribute("medical_boundary_injected", True)
                self.metrics.inc("medical_boundary_prompt_total")
            context = self.context_assembler.assemble(
                system_prompt, user_input, history, knowledge=knowledge, profile=profile
            )
            context_span.set_attribute("history_kept", len(context.history))
            context_span.set_attribute("dropped_items", context.dropped_items)
            context_span.set_attribute("total_tokens", context.total_tokens)
            context_span.set_attribute(
                "operation_history_neutralized", operation_request
            )

        messages = context.to_messages(
            user_input, neutralize_history=operation_request
        )
        tools = self.tool_registry.list_definitions()
        known_tool_names = [d.name for d in tools]
        outcome["messages"] = messages
        outcome["tools"] = tools
        outcome["known_tool_names"] = known_tool_names
        outcome["operation_request"] = operation_request
        # ---- Phase 4 写操作判定（Response Gate）----
        # 与 operation_request 的区别：只要"写"意图（预约/取消/退号/含身份证号），
        # 查询类（查号源/查专家）不进写模式 —— 读取类请求继续流式输出。
        outcome["write_operation"] = is_write_operation(user_input, last_assistant_text)

    async def _chat_turn(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: List[Any],
        known_tool_names: List[str],
        state: TurnState,
        user_input: str,
        trace_id: str,
        turn_number: int,
        request_span: Any,
        result: "AgentEngineResultHolder",
        outcome: Dict[str, Any],
    ) -> AsyncIterator[Event]:
        """兼容委托壳：实现已迁到 ``ModelRunner``（B2 第一批）。

        保留同名方法，``_run_loop`` 与既有单测的调用点零改动；运行时依赖按
        每次调用传入（不在构造期快照），保住既有注入方式
        ``engine.chat_model = FakeChatModel(...)`` 的行为。
        """
        async for _ev in self._model_runner.chat_turn(
            chat_model=self.chat_model,
            retry_config=self.retry_config,
            metrics=self.metrics,
            messages=messages,
            tools=tools,
            known_tool_names=known_tool_names,
            state=state,
            user_input=user_input,
            trace_id=trace_id,
            turn_number=turn_number,
            request_span=request_span,
            result=result,
            outcome=outcome,
        ):
            yield _ev

    async def _execute_tools(
        self,
        *,
        response,
        messages: List[Dict[str, Any]],
        state: TurnState,
        user_id: str,
        trace_id: str,
        result: "AgentEngineResultHolder",
    ) -> AsyncIterator[Event]:
        """兼容委托壳：工具执行已迁到 ``ToolCoordinator``（B2 第三批）。

        消息格式转换以显式 Port 注入协作者；运行时依赖按每次调用传入，
        ``LoopController`` 的 ``execute_tools`` Port 仍指向本委托壳，链路零改动。
        """
        async for _ev in self._tool_coordinator.execute_tools(
            response=response,
            messages=messages,
            state=state,
            user_id=user_id,
            trace_id=trace_id,
            result=result,
            metrics=self.metrics,
            max_tool_calls=self.max_tool_calls,
            tool_failure_threshold=self.tool_failure_threshold,
            tool_registry=self.tool_registry,
            task_tracker=getattr(state, "task_tracker", None) or self.task_tracker,
            secure_executor=self.secure_executor,
        ):
            yield _ev

    # ---------- 编排子步骤（run 的单一职责拆分，逻辑自 run() 原样平移） ----------

    async def _load_history(self, memory_id: str, trace_id: str) -> List[Message]:
        """读会话历史（最近 20 条）+ revision / 未完成 Turn 识别（B4），留 memory.load 跨度。"""
        service = getattr(self, "memory_service", None) or MemoryService()
        with trace_span("memory.load", trace_id=trace_id) as memory_span:
            loaded = await service.load_history(
                self.conversation_store, memory_id, limit=20
            )
            memory_span.set_attribute("message_count", len(loaded.messages))
            memory_span.set_attribute("revision", loaded.revision)
            if loaded.incomplete_turn_ids:
                memory_span.set_attribute(
                    "incomplete_turns", len(loaded.incomplete_turn_ids)
                )
                self.metrics.inc("memory_incomplete_turn_total")
        return loaded.messages

    def _new_turn_state(self, history: List[Message], operation_request: bool) -> TurnState:
        """请求级跨轮状态（E2 收敛）。

        prior_booking：历史里是否真的执行过预约（本次会话早前请求成功挂过号且未取消）。
        是真话依据：模型说"已经预约好了"时不算幻觉，也不做纠正重试。
        """
        return TurnState(
            prior_booking=booking_executed_in_history(history),
            operation_request=operation_request,
        )

    @staticmethod
    def _stamp_run_identity(
        state: TurnState, run_ctx: Optional["RunContext"]
    ) -> TurnState:
        """B4：把本次 Run 的 run_id / turn_id 写入 TurnState（落库身份关联）。"""
        if run_ctx is not None:
            state.run_id = run_ctx.run_id
            state.turn_id = run_ctx.turn_id
        return state

    def _approval_enabled(self) -> bool:
        """审批闭环是否已装配（写操作需一次性确认）。

        以执行器上的 ``approval_service`` 为准 —— 灰度关闭时它是 None，
        此时不注入审批说明（提示词与一期完全一致）。
        """
        executor = getattr(self, "secure_executor", None)
        return getattr(executor, "approval_service", None) is not None

    def _output_guard_enabled(self) -> bool:
        """医疗回复出口扫描是否开启（Phase 9-A）。

        默认开：它的规则只拦"用药建议 / 诊断结论"，正常业务回复（预约成功、
        号源列表、医院流程）不会命中，关掉它没有任何性能收益，只有漏出风险。
        想复现历史行为（比如做对照实验）时用 ``MEDICAL_OUTPUT_GUARD_ENABLED=false``。
        """
        try:
            from xiaozhi.config import get_settings

            return bool(get_settings().medical_output_guard_enabled)
        except Exception:  # pragma: no cover - 配置读不到时按安全侧默认
            logger.warning("读不到 medical_output_guard_enabled，按开启处理")
            return True

    def _time_budget_exceeded(self, started: float, budget=None) -> bool:
        """请求级时间预算是否已用尽。

        B1：``budget``（``ExecutionBudget``）存在时以它为准 —— 读的是入口
        创建的那一份 deadline，不再在阶段内部重新推导剩余时间。旧调用点
        不传 budget 时保持原有语义，供既有单测与灰度路径平滑过渡。
        """
        if budget is not None:
            return bool(budget.time_exceeded)
        return (
            self.request_timeout is not None
            and time.monotonic() - started > self.request_timeout
        )

    def _circuit_is_open(self) -> bool:
        """模型熔断器是否处于打开状态。"""
        return self.circuit_breaker is not None and not self.circuit_breaker.allow()

    async def _degrade_on_time_budget(
        self, user_input: str, trace_id: str, result: "AgentEngineResultHolder"
    ) -> AsyncIterator[Event]:
        """时间预算用尽：返回已生成内容 + 提示语（不再调模型）。"""
        result.degraded = True
        yield DegradedEvent(
            trace_id=trace_id,
            metadata={"component": "request", "reason": "time_budget_exceeded"},
        )
        hint = "\n\n（响应已达时间上限，先返回已生成的内容。）"
        result.text += hint
        yield TextResponseEvent(trace_id=trace_id, metadata={"delta": hint})

    async def _degrade_on_circuit_open(
        self, user_input: str, trace_id: str, result: "AgentEngineResultHolder"
    ) -> AsyncIterator[Event]:
        """模型熔断打开：直接返回本地规则分导诊建议。"""
        result.degraded = True
        fallback = degraded_reply(user_input)
        result.text += fallback
        yield TextResponseEvent(trace_id=trace_id, metadata={"delta": fallback})
        yield DegradedEvent(
            trace_id=trace_id,
            metadata={"component": "model", "reason": "circuit_open"},
        )
        logger.warning("模型熔断器打开，返回规则应答：trace=%s", trace_id)

    async def _degrade_on_model_error(
        self,
        call_error: Exception,
        emitted_this_turn: bool,
        user_input: str,
        trace_id: str,
        result: "AgentEngineResultHolder",
    ) -> AsyncIterator[Event]:
        """模型调用失败：记录熔断并给可读降级文案（不暴露内部错误）。

        已向用户吐出过文本时不再补降级文案，否则前端会出现重复文字。
        """
        if self.circuit_breaker is not None:
            self.circuit_breaker.record_failure()
        result.error = str(call_error)
        result.degraded = True
        logger.warning("模型调用失败：trace=%s error=%s", trace_id, call_error)
        if not emitted_this_turn:
            fallback = degraded_reply(user_input)
            result.text += fallback
            yield TextResponseEvent(trace_id=trace_id, metadata={"delta": fallback})
        yield DegradedEvent(
            trace_id=trace_id,
            metadata={"component": "model", "error": str(call_error)},
        )

    def _has_pending_approval_token(self) -> bool:
        """本请求是否带了有效的审批 token（用户已点过「确认执行」）。

        请求级 contextvar 由 routes 层设置 —— 模型输出永远碰不到它。
        """
        try:
            ctx = get_approval_context()
        except Exception:  # pragma: no cover - contextvar 未设置时的兜底
            return False
        return bool(getattr(ctx, "approval_token", ""))

    def _retry_with_approval_hint(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Any],
        state: TurnState,
        response: Any,
        trace_id: str,
    ) -> bool:
        """带审批 token 却没有工具调用 → 追加强制指令再试一轮。

        2026-11-11 第十轮事故：用户点了「确认执行」，前端带一次性 token 重发，
        模型却输出「请在确认窗口核对上述信息并确认预约。未确认前不会进行实际
        挂号操作。」—— 既不是成功承诺也不是叙述承诺，三个检测全部漏判 →
        零工具调用收尾 → **token 白拿、预约没有发生**，而用户看到的却是
        "请在确认窗口核对"（确认窗早就关了，用户会以为系统没认出他已经确认）。

        这里不能靠正则穷举模型的说法，改为在**引擎层**兜底：
        带 token 的请求必须产生写操作，否则补一轮"必须真的调工具"的强指令。

        返回 True 表示已追加指令、调用方应当再跑一轮。
        """
        # 独立计数：**最多补一轮**。
        #
        # 不能用 ``state.corrective_used`` 判断 —— 那是"纠正重试被消费的次数"，
        # 而本方法走的是另一条路径（直接 append 指令），不会经过 consume_corrective，
        # 于是 ``corrective_used`` 一直是 0 → 每次都返回 True → 无限重试。
        # 真机实测：模型被追问后连续 5 轮重复同一句失败原因，
        # 用户看到同一段话被刷了 5 遍。
        # 前置条件：本请求必须真的带了审批 token（routes 层经 contextvar 下发）。
        # 没带 token 的零工具调用轮走纠正重试（_schedule_corrective_retry），
        # 与本兜底互不相干。
        if not self._has_pending_approval_token():
            return False
        if state.approval_forced_retry_done:
            logger.warning(
                "带审批 token 仍未调用工具，放弃强制重试（避免重复刷屏）：trace=%s",
                trace_id,
            )
            return False
        # 2026-11-11 Phase 3a 真机补充：判据必须是「**本次请求**从未调过工具」
        # （tool_call_count==0），而不是「本轮没有 tool_calls」——
        # 执行轮正常时序是"消费 token → 调工具（如返回 ALREADY_EXISTS）→
        # 模型下一轮转述结果"，转述轮本来就不该再调工具。
        # 漏了累计条件会把如实转述误判成"token 白拿"，强制重试一轮 →
        # 同一句在界面上重复输出两遍（8082 真机实测）。
        if state.tool_call_count > 0:
            logger.debug(
                "带审批 token 的请求已发生过工具调用（count=%d），无需强制重试：trace=%s",
                state.tool_call_count,
                trace_id,
            )
            return False
        state.approval_forced_retry_done = True
        messages.append(
            {
                "role": "user",
                "content": APPROVAL_EXECUTION_PROMPT,
            }
        )
        logger.warning(
            "带审批 token 却未调用工具，追加强制执行指令重试：trace=%s", trace_id
        )
        return True

    async def _execute_approved_operation(
        self,
        *,
        user_id: str,
        trace_id: str,
        state: TurnState,
        result: "AgentEngineResultHolder",
    ) -> AsyncIterator[Event]:
        """带审批 token 却零工具调用 → 服务端按审批记录**直接执行**。

        2026-11-12 真机：用户点了「确认执行」，7B 连续两轮"只说不做"
        （"请在确认窗口核对…" → 收到强制指令后又说"正在为您提交预约"），
        两轮都零工具调用 —— token 白拿、预约没发生，用户却被告知"正在提交"。
        同一时间后端的强制重试已经是"求模型配合"，模型不配合就必然失败。

        这件事本来不需要模型配合：token 是用户亲手点下的确认凭据，参数是
        用户在确认窗里核对过的那一组（``record.canonical_args``），执行器
        只需要照做。所以这里把执行权从模型手里收回来。

        **没有任何绕过审批的路径**：仍走 ``SecureToolExecutor.execute()``，
        L0 原子消费一次性 token / L1 权限 / L2 参数校验 / L3 注入防护 /
        L4 执行+审计 全部照旧生效，重放、过期、越权、跨会话、跨工具依旧拒绝。
        变的是"谁发起这次调用"。

        执行完成（无论成败）置位 ``state.approval_auto_executed``，
        调用方据此收尾；token 已被消费 / 无 token / 记录缺参数时什么都不做，
        静默交回原链路。
        """
        if not self._has_pending_approval_token():
            return
        # 本请求**已经真的执行过写操作**（模型自己调了工具、token 已被原子消费）
        # → 不必再探一次：探也是 `invalid_or_replayed`，日志里还会打出
        # 「审批兜底跳过（token 不可用）」，让人误以为走的是兜底。
        # 2026-11-13 真机：执行轮 turn0 模型正常调工具成功，turn1 转述收尾时
        # 兜底又探了一次 → WARNING 与 trace 上的 `tool.execute success=true` 互相矛盾。
        if state.write_results:
            logger.debug(
                "本请求已执行过写操作（token 已消费），跳过审批兜底：trace=%s",
                trace_id,
            )
            return
        service = getattr(self.secure_executor, "approval_service", None)
        if service is None:
            return
        ctx = get_approval_context()
        session_id = getattr(ctx, "session_id", "") or user_id or "default"
        try:
            # 预检**不消费**：真正的原子消费在 L0 门控里，绑定的仍是
            # 实际执行的参数 —— 这里只借 token 找到"用户确认了哪件事"。
            record = service.inspect_token(
                ctx.approval_token, ctx.principal, session_id=session_id
            )
        except ApprovalRejected as exc:
            logger.warning(
                "审批兜底跳过（token 不可用，交给原链路）：trace=%s reason=%s",
                trace_id,
                exc.reason_code,
            )
            return

        tool_name = record.tool_name
        args = dict(record.canonical_args or {})
        tool = self.tool_registry.get(tool_name)
        if tool is None or not args:
            logger.warning(
                "审批兜底跳过（工具未注册或缺可执行参数）：tool=%s has_args=%s trace=%s",
                tool_name,
                bool(args),
                trace_id,
            )
            return

        call_id = f"auto-{record.approval_id}"
        # B3-3：优先用本次 Run 的独立绑定（run() 派生），避免并发请求共用
        # 单例 tracker；直接单测没有 state.task_tracker 时回退 self.task_tracker。
        tracker = getattr(state, "task_tracker", None) or self.task_tracker
        log_context = (
            f"trace={trace_id} tool={tool_name} approval={record.approval_id}"
        )
        tool_exec_id = None
        start_failed = False
        result_known = False
        tool_result = None
        # B3-3：取消保护覆盖「STARTED 落库 → 执行 → 终态落库」整段
        # （与 ToolCoordinator 同口径，共用 settle_cancelled_tool）。
        try:
            # ---- B3-2：审批兜底路径同样受写操作 STARTED 强保证约束 ----
            start = None
            if tracker is not None:
                start = await run_sync_io(
                    tracker.try_tool_started, call_id, tool_name, args
                )
            tool_exec_id = start.tool_execution_id if start else None
            start_failed = bool(start and start.status is ToolStartStatus.FAILED)
            if start_failed:
                self.metrics.inc("task_started_failed_total")

            yield ToolExecuteEvent(
                trace_id=trace_id,
                metadata={
                    "tool_name": tool_name,
                    "tool_id": call_id,
                    "approval_auto_execution": True,
                },
            )

            with trace_span("tool.execute", trace_id=trace_id) as tool_span:
                tool_span.set_attribute("tool_name", tool_name)
                tool_span.set_attribute("approval_auto_execution", True)
                tool_span.set_attribute("approval_id", record.approval_id)
                if start_failed and tool_name in WRITE_TOOL_NAMES:
                    # 规则 8：关键记录不可写 → 即使已有用户审批也拒绝进入副作用阶段
                    self.metrics.inc("task_started_failed_write_total")
                    tool_span.set_error("task_start_failed")
                    logger.warning(
                        "审批兜底执行被拒（STARTED 落库失败）："
                        "trace=%s tool=%s approval=%s",
                        trace_id,
                        tool_name,
                        record.approval_id,
                    )
                    tool_result = ToolResult.fail(
                        f"任务追踪暂不可用，已阻止写操作【{tool_name}】执行，请稍后重试。",
                        error_type="TaskStartUnavailable",
                    )
                else:
                    try:
                        tool_result = await self.secure_executor.execute(
                            SecureToolCall(
                                tool_name=tool_name,
                                args=args,
                                user_id=user_id,
                                trace_id=trace_id,
                            ),
                            tool,
                        )
                        result_known = True
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # 兜底：工具异常不外泄
                        logger.exception("审批兜底执行异常：trace=%s", trace_id)
                        tool_result = ToolResult.fail(
                            f"工具执行异常：{type(exc).__name__}",
                            error_type="ToolExecutionError",
                        )
                tool_span.set_attribute("success", tool_result.success)
                tool_span.set_attribute("result_preview", tool_result.content[:160])
                if (tool_result.metadata or {}).get("audit_after_failed"):
                    tool_span.set_attribute("needs_review", True)

            if tool_result.success:
                state.record_tool_success(tool_name)
            else:
                state.record_tool_failure(tool_name, tool_result)
            # 完成态判定以业务结果为准（Response Gate 与落库都读这份账本）
            state.record_write_result(tool_name, tool_result)

            meta = tool_result.metadata or {}
            authoritative_status = meta.get("authoritative_status")
            if authoritative_status == "UNKNOWN" and tool_name in WRITE_TOOL_NAMES:
                self.metrics.inc("tool_unknown_total")
            if meta.get("audit_after_failed"):
                # B3-3（规则 9）：副作用已提交、审计未落盘 → 待核查，不得假装回滚
                state.mark_needs_review("audit_after_failed")
                tracker_mark = getattr(tracker, "mark_needs_review", None)
                if tracker_mark is not None:
                    await run_sync_io(tracker_mark, "audit_after_failed")
                logger.warning(
                    "审批兜底工具已执行但执行后审计失败，任务标记待核查："
                    "trace=%s tool=%s approval=%s",
                    trace_id,
                    tool_name,
                    record.approval_id,
                )

            if tracker is not None and not (
                start_failed and tool_name in WRITE_TOOL_NAMES
            ):
                finish_kwargs: Dict[str, Any] = {"success": tool_result.success}
                if authoritative_status is not None:
                    finish_kwargs["authoritative_status"] = authoritative_status
                await run_sync_io(
                    tracker.tool_finished,
                    tool_exec_id,
                    tool_name,
                    **finish_kwargs,
                )
        except asyncio.CancelledError:
            await settle_cancelled_tool(
                tracker=tracker,
                metrics=self.metrics,
                tool_exec_id=tool_exec_id,
                tool_name=tool_name,
                tool_result=tool_result,
                result_known=result_known,
                log_context=log_context,
            )
            raise
        self.metrics.record_tool(tool_name, tool_result.success)
        self.metrics.observe("tool_duration_ms", tool_result.execution_time * 1000)
        self.metrics.inc("approval_auto_executions")

        reply = approved_operation_reply(tool_result)

        # 三段式落库所需的配对消息：assistant(tool_calls) 的叙述段留空 ——
        # 模型那句"请在确认窗口核对"绝不能进历史（落历史等于教它下一轮照抄）。
        state.approval_auto_executed = True
        state.set_narration("")
        state.set_final_reply(reply)
        result.text = reply
        result.tool_calls.append(
            ToolCall(id=call_id, name=tool_name, arguments=args)
        )
        state.add_tool_result(
            Message.tool_result(
                tool_result.content,
                call_id,
                tool_name,
                is_error=tool_result.is_error,
                error_type=tool_result.error_type,
            )
        )

        logger.warning(
            "模型带审批 token 却未调用工具，已服务端确定性执行：tool=%s success=%s trace=%s",
            tool_name,
            tool_result.success,
            trace_id,
        )
        yield ToolResultEvent(
            trace_id=trace_id,
            metadata={
                "tool_id": call_id,
                "tool_name": tool_name,
                "is_error": tool_result.is_error,
                "content_length": len(tool_result.content),
                "result_preview": tool_result.content[:160],
                "duration_ms": round(tool_result.execution_time * 1000, 2),
                "approval_auto_execution": True,
            },
        )
        yield TextResponseEvent(trace_id=trace_id, metadata={"delta": reply})

    def _schedule_corrective_retry(
        self,
        response,
        messages: List[Dict[str, Any]],
        state: TurnState,
    ) -> bool:
        """无工具调用收尾：记录最终回复，命中幻觉/误报则追加纠正提示。

        返回 True 表示需要纠正重试一轮（调用方负责 turn+=1 并 continue）。
        narrated 叙述承诺检测已收敛进拦截器链（_chat_turn）。
        """
        state.set_final_reply(response.text)
        corrective_fired, corrective_kind = state.consume_corrective()
        if not corrective_fired:
            return False
        if corrective_kind != "action":
            self.metrics.inc("false_confirmation_retries")
        messages.append(
            {"role": "user", "content": corrective_prompt(corrective_kind)}
        )
        return True

    async def _run_loop(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: List[Any],
        known_tool_names: List[str],
        state: TurnState,
        user_input: str,
        user_id: str,
        trace_id: str,
        request_span,
        started: float,
        result: "AgentEngineResultHolder",
        outcome: Dict[str, Any],
        budget=None,
    ) -> AsyncIterator[Event]:
        """兼容委托壳：主循环已迁到 ``LoopController``（B2 第二批）。

        保留同名方法，``_run_body`` 与既有单测调用点零改动；运行时依赖按
        每次调用传入，协作者实例不持有任何请求级状态。
        """
        async for _ev in self._loop_controller.run_loop(
            messages=messages,
            tools=tools,
            known_tool_names=known_tool_names,
            state=state,
            user_input=user_input,
            user_id=user_id,
            trace_id=trace_id,
            request_span=request_span,
            started=started,
            result=result,
            outcome=outcome,
            budget=budget,
            max_turns=self.max_turns,
            circuit_breaker=self.circuit_breaker,
        ):
            yield _ev

    async def _finalize_response_gate(
        self,
        state: TurnState,
        result: "AgentEngineResultHolder",
        trace_id: str,
    ) -> AsyncIterator[Event]:
        """兼容委托壳：Response Gate 已迁到 ``RunFinalizer``（B3-4）。

        保留同名方法，``_run_body`` 与既有单测调用点零改动；``metrics``
        按每次调用从 self 现取，协作者实例不持有任何请求级状态。
        """
        async for _ev in self._run_finalizer.finalize_response_gate(
            state=state,
            result=result,
            trace_id=trace_id,
            metrics=self.metrics,
        ):
            yield _ev

    async def _persist_and_extract(
        self,
        *,
        memory_id: str,
        history: List[Message],
        user_input: str,
        state: TurnState,
        result: "AgentEngineResultHolder",
        trace_id: str,
    ) -> AsyncIterator[Event]:
        """兼容委托壳：落库 + 画像抽取已迁到 ``RunFinalizer``（B3-4）。

        ``persister`` / ``memory_service`` / ``conversation_store`` /
        ``profile_service`` / ``profile_task_manager`` 按每次调用从 self
        现取（构造后替换依赖的既有装配与单测方式继续生效）。
        """
        async for _ev in self._run_finalizer.persist_and_extract(
            memory_id=memory_id,
            history=history,
            user_input=user_input,
            state=state,
            result=result,
            trace_id=trace_id,
            persister=self.persister,
            conversation_store=self.conversation_store,
            profile_service=self.profile_service,
            memory_service=getattr(self, "memory_service", None) or MemoryService(),
            metrics=self.metrics,
            profile_task_manager=getattr(self, "profile_task_manager", None),
        ):
            yield _ev

    async def _finalize(
        self,
        *,
        result: "AgentEngineResultHolder",
        state: TurnState,
        turns: int,
        trace_id: str,
        started: float,
    ) -> AsyncIterator[Event]:
        """兼容委托壳：指标收口 + 任务终态化 + AgentEnd 已迁到 ``RunFinalizer``（B3-4）。

        走到这里的都是正常完成 / 短路完成路径，Run 级 outcome 显式传
        ``completed``；取消 / 异常 / 断开由 ``AgentEngine.run()`` 的
        ``finally`` 兜底（B3-3），不经过本方法。
        """
        async for _ev in self._run_finalizer.finalize(
            "completed",
            result=result,
            state=state,
            turns=turns,
            trace_id=trace_id,
            started=started,
            metrics=self.metrics,
            task_tracker=self.task_tracker,
        ):
            yield _ev

