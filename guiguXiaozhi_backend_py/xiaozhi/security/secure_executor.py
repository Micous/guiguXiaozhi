"""安全执行器 —— 四层安全流（对齐参考项目 mini_harness/security/secure_executor.py）。

    L1 权限决策  →  L2 参数校验  →  L3 注入防护  →  L4 执行 + 审计

任何一层不通过，都不会真正执行工具；拒绝原因会作为结构化结果返回给模型，
让它自己调整，而不是让整轮对话失败。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from xiaozhi.core.tool import Tool, ToolDefinition, ToolResult
from xiaozhi.runtime.response_gate import UNKNOWN_NOTICE
from xiaozhi.tools.result_validator import retry_decision, validate_result_schema
from xiaozhi.ops.audit import AuditLogger, AuditWriteError
from xiaozhi.security.approval_service import (
    ApprovalRejected,
    ApprovalService,
    get_approval_context,
)
from xiaozhi.security.injection import detect_injection
from xiaozhi.security.principal import CHAT_WRITE_SCOPE
from xiaozhi.security.permissions import (
    Decision,
    PermissionDecisionEngine,
    approval_scope_for_args,
)
from xiaozhi.tools.argument_normalizer import (
    normalize_arguments_by_schema,
    validate_arguments,
)

logger = logging.getLogger(__name__)


@dataclass
class ToolCall:
    """一次工具调用"""

    tool_name: str
    args: Dict[str, Any]
    user_id: str = "anonymous"
    trace_id: str = ""


class SecureToolExecutor:
    """把权限、校验、注入防护串起来的工具执行器"""

    def __init__(
        self,
        permission_engine: PermissionDecisionEngine,
        no_ui_policy: str = "allow",
        approval_callback: Optional[Callable[[str, ToolCall], Awaitable[bool]]] = None,
        audit_logger: Optional[AuditLogger] = None,
        approval_service: Optional[ApprovalService] = None,
        metrics: Any = None,
    ) -> None:
        # no_ui_policy 是安全兜底开关，拼错字符串等于静默改策略 —— 启动即报错
        if no_ui_policy not in ("allow", "deny"):
            raise ValueError(
                f"no_ui_policy 只能是 'allow' 或 'deny'，收到：{no_ui_policy!r}"
            )
        self.permission_engine = permission_engine
        self.no_ui_policy = no_ui_policy
        self.approval_callback = approval_callback
        self.audit_logger = audit_logger
        # Phase 6：审计写失败时计数（fail-closed 下这是"工具为何全部拒绝"的第一现场）
        self.metrics = metrics
        # Phase 2 灰度：未装配审批服务时，下面整段门控完全不进入执行路径
        self.approval_service = approval_service

    def _audit(self, event_type: str, **fields: Any) -> None:
        """写审计；``AuditWriteError`` 由调用方决定是拒绝执行还是只告警。"""
        if self.audit_logger is None:
            return
        try:
            self.audit_logger.record(event_type, **fields)
        except AuditWriteError:
            if self.metrics is not None:
                self.metrics.inc("audit_write_failed_total")
            raise

    def _audit_before_execution(self, event_type: str, **fields: Any) -> Optional[ToolResult]:
        """执行**前**的必备留痕。

        fail-closed 下审计没落成就没有"这次操作发生过"的证据 —— 直接拒绝执行。
        只读工具同样拒绝：审计缺口无法区分"读"与"写"，放开读等于留下无痕访问。
        """
        try:
            self._audit(event_type, **fields)
        except AuditWriteError as exc:
            logger.error("审计不可用，拒绝执行工具：%s", exc)
            return ToolResult.fail(
                "审计服务不可用，出于安全考虑本次操作未执行，请稍后重试。",
                error_type="AuditUnavailable",
            )
        return None

    def _audit_after_execution(self, event_type: str, **fields: Any) -> bool:
        """执行**后**的审计。此时副作用已经发生，fail-closed 无从挽回，只能留痕。

        B3-3：返回是否成功。失败时调用方把 ``audit_after_failed`` 写进
        ``ToolResult.metadata``，由 ToolCoordinator 把任务标记为待核查
        （方案 §4 规则 9：不得假装副作用回滚）。
        """
        try:
            self._audit(event_type, **fields)
            return True
        except AuditWriteError as exc:
            if self.metrics is not None:
                self.metrics.inc("audit_after_failed_total")
            logger.error("工具已执行但审计写入失败（须对账）：%s", exc)
            return False

    async def execute(self, tool_call: ToolCall, tool: Tool) -> ToolResult:
        """执行一次工具调用（四层安全流 + Phase 2 审批门控）"""
        scope = approval_scope_for_args(tool_call.args)
        definition = tool.definition()

        # ---- L0.5 逐工具权限契约（B7，方案 §3.2 规则 3）----
        # permissions_required 必须逐项校验，不靠 YAML _policy 或 CHAT_WRITE_SCOPE
        # 代替；认证关闭时沿用一期行为（无 Principal 可判定）。
        ctx = get_approval_context()
        if ctx.auth_enabled:
            missing = [
                s for s in definition.permissions_required
                if not ctx.principal.has_scope(s)
            ]
            if missing:
                if self.metrics is not None:
                    self.metrics.inc("tool_scope_denied_total")
                logger.warning(
                    "工具所需 scope 缺失：tool=%s missing=%s trace=%s",
                    tool_call.tool_name, missing, tool_call.trace_id,
                )
                return self._approval_denied(
                    "missing_tool_scope",
                    f"当前账号缺少工具【{tool_call.tool_name}】所需权限："
                    f"{'、'.join(missing)}，操作未执行。",
                )

        # ---- L0 审批门控（灰度：approval_service=None 时整段不进入执行路径）----
        # 写工具必须先有「用户明确确认」签发的、绑定本次参数的一次性 token。
        # 模型自述「已同意」、请求体里塞 approved=true、YAML 里的 OVERRIDE
        # 都不能绕过这里 —— 决策只认 ApprovalService 的持久化状态。
        approval_granted = False
        if self.approval_service is not None and definition.is_write:
            # 审批绑定的是「实际执行的参数」，所以归一化必须前置：
            # 否则模型传 camelCase 别名时会出现「确认 A、执行 B」。
            canonical_args = normalize_arguments_by_schema(
                dict(tool_call.args or {}), definition
            )
            # 审批弹窗**之前**的确定性参数预校验。
            # 真机 2026-11-12：L0 先生成 PENDING 并弹确认窗，参数校验却要等
            # 用户点确认、带 token 重发、进入 tool.call() 才跑 —— 用户核对了
            # 一组本院根本不存在的科室，白等 43 秒后仍被拒。这里只拦模型
            # 改不了的事实（不存在的科室），缺字段/格式错仍留给工具层。
            # 必须在 _approval_gate 之前：一旦 create() 落库，确认窗已经弹出。
            prevalidate = getattr(tool, "prevalidate_args", None)
            prevalidation_error = (
                prevalidate(canonical_args) if prevalidate is not None else ""
            )
            if prevalidation_error:
                logger.warning(
                    "审批门控前参数预校验未通过，不生成 PENDING：tool=%s trace=%s reason=%s",
                    tool_call.tool_name,
                    tool_call.trace_id,
                    prevalidation_error,
                )
                return ToolResult.fail(
                    f"参数校验未通过：{prevalidation_error}。请根据提示修正参数后重新调用。",
                    error_type="ValidationError",
                )
            gate, effective_args = self._approval_gate(tool_call, canonical_args)
            if gate is not None:
                return gate
            if effective_args is not None:
                # 审批确认的参数优先（模型两轮输出不一致时，以用户确认为准）
                canonical_args = effective_args
            tool_call.args = canonical_args
            approval_granted = True

        # ---- L1 权限决策 ----
        decision = self.permission_engine.decide(
            tool_call.tool_name, tool_call.user_id, scope, tool_call.trace_id
        )
        denied_by_audit = self._audit_before_execution(
            "permission_decision",
            decision=decision.value,
            tool_name=tool_call.tool_name,
            user_id=tool_call.user_id,
            trace_id=tool_call.trace_id,
            args=tool_call.args,
        )
        if denied_by_audit is not None:
            return denied_by_audit
        if decision == Decision.DENY:
            return ToolResult.fail(
                f"工具【{tool_call.tool_name}】已被安全策略禁止调用。",
                error_type="PermissionDenied",
            )
        if decision == Decision.ASK_USER:
            if approval_granted:
                # 已通过持久化审批闭环核验，不再走「无 UI 放行」这条兜底路径
                logger.info("审批闭环已核验，跳过 ASK：tool=%s", tool_call.tool_name)
            elif self.approval_callback is None:
                # 无交互通道：按配置的兜底策略处理
                if self.no_ui_policy == "allow":
                    logger.info(
                        "无交互通道，按 no_ui=allow 放行工具 %s", tool_call.tool_name
                    )
                else:
                    return ToolResult.fail(
                        f"工具【{tool_call.tool_name}】需要用户确认，但当前没有确认通道。",
                        error_type="ApprovalRequired",
                    )
            else:
                approved = await self.approval_callback(tool_call.user_id, tool_call)
                if not approved:
                    return ToolResult.fail(
                        f"用户拒绝了工具【{tool_call.tool_name}】的调用。",
                        error_type="UserRejected",
                    )
                self.permission_engine.record_approval(
                    tool_call.user_id, tool_call.tool_name, scope, tool_call.trace_id
                )

        # ---- L2 参数校验（注入防护在 L3）----
        # 先按 schema 归一化（参数名/camel/中文描述别名/位置兜底），再校验
        # required/type/enum，最后做通用体检。工具内部的旧版归一化保持
        # 幂等兼容 —— 双层归一化结果一致。
        tool_call.args = normalize_arguments_by_schema(tool_call.args, definition)
        invalid = validate_arguments(tool_call.args, definition)
        if invalid:
            return ToolResult.fail(invalid, error_type="ValidationError")
        invalid = self._validate_generic(tool_call, definition)
        if invalid:
            return ToolResult.fail(invalid, error_type="ValidationError")

        # ---- L3 注入防护 ----
        for key, value in tool_call.args.items():
            if not isinstance(value, str):
                continue
            finding = detect_injection(value)
            if finding.detected:
                logger.warning(
                    "检测到疑似注入：trace=%s tool=%s key=%s reason=%s",
                    tool_call.trace_id,
                    tool_call.tool_name,
                    key,
                    finding.reason,
                )
                return ToolResult.fail(
                    "输入中包含疑似越权指令，已拒绝执行。",
                    error_type="PromptInjection",
                )

        # ---- L4 执行（强制执行 ToolDefinition.timeout_seconds）+ 审计 ----
        # asyncio.wait_for 只控制本地等待，不代表远端停止处理：
        # 写工具超时 → authoritative_status=UNKNOWN（可能已产生副作用，须对账）；
        # 只读工具超时 → 确定失败，不制造 phantom UNKNOWN（B3-3 口径）。
        timeout = float(definition.timeout_seconds)
        try:
            result = await asyncio.wait_for(
                tool.timed_call(tool_call.args), timeout=timeout
            )
        except asyncio.TimeoutError:
            if self.metrics is not None:
                self.metrics.inc("tool_timeout_total")
            logger.warning(
                "工具执行超时：tool=%s timeout=%.1fs trace=%s",
                tool_call.tool_name, timeout, tool_call.trace_id,
            )
            if definition.is_write:
                result = ToolResult.fail(
                    UNKNOWN_NOTICE,
                    error_type="ToolTimeout",
                    authoritative_status="UNKNOWN",
                    timeout_seconds=timeout,
                )
            else:
                result = ToolResult.fail(
                    f"工具【{tool_call.tool_name}】查询超时（{timeout:g}s），请稍后重试。",
                    error_type="ToolTimeout",
                    timeout_seconds=timeout,
                )
            result.execution_time = timeout
        except asyncio.CancelledError:
            # 外部取消由 ToolCoordinator.settle_cancelled_tool 收口
            raise
        except Exception as exc:  # 兜底：工具异常不外泄
            logger.exception("工具执行异常")
            result = ToolResult.fail(
                f"工具执行异常：{type(exc).__name__}: {exc}", error_type="ToolExecutionError"
            )

        # ---- B7：结果结构校验 + 重试策略解释 ----
        violation = validate_result_schema(result, definition)
        if violation:
            if self.metrics is not None:
                self.metrics.inc("tool_result_schema_violation_total")
            result.metadata = dict(result.metadata or {})
            result.metadata["result_schema_violation"] = violation
            if definition.is_write:
                # 副作用可能已提交，绝不宣称失败或回滚 → 结果待核实
                result.metadata["authoritative_status"] = "UNKNOWN"
            else:
                result = ToolResult.fail(violation, error_type="ResultSchemaViolation")
        result.metadata = dict(result.metadata or {})
        result.metadata["retry_decision"] = retry_decision(definition, result)

        audit_after_ok = self._audit_after_execution(
            "tool_execution",
            tool_name=tool_call.tool_name,
            user_id=tool_call.user_id,
            trace_id=tool_call.trace_id,
            success=result.success,
            error_type=result.error_type,
            duration_ms=round(result.execution_time * 1000, 2),
            result_preview=result.content[:200],
        )
        if not audit_after_ok:
            # 副作用可能已提交，不能伪装成失败/回滚；把「待核查」事实带给上层。
            result.metadata = dict(result.metadata or {})
            result.metadata["audit_after_failed"] = True
        return result

    def _approval_gate(
        self, tool_call: ToolCall, canonical_args: Dict[str, Any]
    ) -> Tuple[Optional[ToolResult], Optional[Dict[str, Any]]]:
        """L0：写工具执行前的授权闭环核验。

        返回 ``(拒绝结果, 生效参数)``：
          * 拒绝结果非 None → 不允许执行；
          * 生效参数非 None → **覆盖**本次执行的参数（用户确认过的那组）。

        决策只认 ``ApprovalService`` 的持久化状态 + contextvar 里的请求级上下文：
          * 模型自述「用户已经同意」、请求体塞 ``approved=true``、
            YAML 里的 OVERRIDE 策略、进程内的 ``_approvals`` 缓存，
            一律不能替代这里（审计 P0-02 验收 1/7）。
          * 无 token → 生成 PENDING 请求并拒绝执行，由前端确认 UI 展示；
          * 有 token → 原子消费；参数与确认时不一致时，**以审批记录里的
            参数执行**（用户确认的是哪组参数就按哪组执行，2026-11-11 真机事故）。
        """
        ctx = get_approval_context()
        principal = ctx.principal
        session_id = ctx.session_id or tool_call.user_id or "default"

        # 验收 6：缺 required scope 直接拒绝，且发生在任何执行尝试之前
        if ctx.auth_enabled and not principal.has_scope(CHAT_WRITE_SCOPE):
            return (
                self._approval_denied(
                    "missing_scope", "当前账号缺少 chat:write 权限，写操作未执行。"
                ),
                None,
            )

        if ctx.approval_token:
            try:
                _record, effective_args = self.approval_service.consume(
                    ctx.approval_token,
                    principal,
                    session_id=session_id,
                    tool_name=tool_call.tool_name,
                    canonical_args=canonical_args,
                )
            except ApprovalRejected as exc:
                logger.warning(
                    "审批消费失败：tool=%s reason=%s trace=%s",
                    tool_call.tool_name,
                    exc.reason_code,
                    tool_call.trace_id,
                )
                return (
                    self._approval_denied(
                        exc.reason_code,
                        f"审批校验未通过（{exc.reason_code}），操作未执行。",
                    ),
                    None,
                )
            # 以**用户确认过的那组参数**执行（模型两轮输出不一致时尤其重要）
            if effective_args != canonical_args:
                logger.info(
                    "按审批确认的参数执行：tool=%s", tool_call.tool_name
                )
            logger.info("审批一次性消费成功：tool=%s", tool_call.tool_name)
            return None, effective_args

        record = self.approval_service.create(
            principal,
            session_id,
            tool_call.tool_name,
            canonical_args,
            required_scopes=[CHAT_WRITE_SCOPE],
        )
        detail = self.approval_service.detail(record.approval_id, principal)
        denied_by_audit = self._audit_before_execution(
            "approval_required",
            tool_name=tool_call.tool_name,
            user_id=tool_call.user_id,
            trace_id=tool_call.trace_id,
            approval_id=record.approval_id,
        )
        if denied_by_audit is not None:
            # 审批请求已落库但本次不执行：用户确认后重放仍可走正常链路，
            # 所以这里不必回滚审批记录（回滚反而会让前端拿到的 PENDING 失效）。
            return denied_by_audit, None
        return (
            ToolResult.fail(
                f"工具【{tool_call.tool_name}】需要您核对信息并明确确认，尚未执行。",
                error_type="ApprovalRequired",
                approval={
                    "decision": "REQUIRE_APPROVAL",
                    "reason_code": "pending_confirmation",
                    "detail": detail,
                    "message": (
                        f"该操作（{tool_call.tool_name}）需要您核对信息并明确确认后才会执行，"
                        "请在确认窗口核对参数；未确认前不会挂号或取消。"
                    ),
                },
            ),
            None,
        )

    @staticmethod
    def _approval_denied(reason_code: str, message: str) -> ToolResult:
        return ToolResult.fail(
            message,
            error_type="ApprovalRejected",
            approval={"decision": "DENY", "reason_code": reason_code, "message": message},
        )

    @staticmethod
    def _validate_generic(
        tool_call: ToolCall, definition: Optional[ToolDefinition] = None
    ) -> Optional[str]:
        """通用入参体检：尊重 JSON Schema 声明的类型，字符串单独做长度限制。

        B7（方案 §3.2 规则 4）：不再把所有参数强制要求为字符串；``validate_arguments``
        已按 schema 校验类型，这里只对声明为 string 的参数坚持字符串，
        并对任意字符串值做 512 字符上限检查。
        """
        declared = (
            {p.name: p.type for p in definition.parameters}
            if definition is not None else {}
        )
        for key, value in tool_call.args.items():
            if value is None:
                continue
            if isinstance(value, str):
                if len(value) > 512:
                    return f"参数 {key} 过长（超过 512 字符）。"
                continue
            if declared.get(key, "string") == "string":
                return f"参数 {key} 必须是字符串，收到的是 {type(value).__name__}。"
        return None
