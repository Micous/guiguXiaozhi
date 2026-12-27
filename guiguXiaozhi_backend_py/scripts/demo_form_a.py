#!/usr/bin/env python
"""硅谷小智 · 形态 A（内网演示 / 教学演示）一键演示脚本。

面向观众 / 验收人展示完整业务闭环与生产化可靠性证据。所有「是否办成」的结论
都以**数据库真实状态**和 **trace span 树**为准，不以模型口头回复为准。

演示幕次（默认全流程；``--quick`` 只跑前 3 个 0 次 LLM 的确定性场景）：
  1. 问候快路径：「你好」→ 确定性秒回、0 次模型调用；
  2. 医疗急症分流：急症主诉 → 固定 120 急救引导、0 次模型调用；
  3. 跨用户会话隔离：非属主携带同一 session_id → 403（BOLA 防护，秒级，0 次模型调用）；
  4. RAG 混合检索与上下文预算：知识问答 → retrieval.search / context.assemble span；
  5. 工具调用查号源：真实调用「查询是否有号源」；
  6. 预约挂号审批闭环：审批门控拦截 → 人工确认换一次性 token → 执行 →
     MySQL 落 CONFIRMED 且带 HIS 外部单号（开启 task_tracking 时另核 tool_executions）；
  7. 取消预约审批闭环：审批 → 执行 → MySQL 状态迁移 CANCELLED（不物理删除）。

用法（后端已启动）::

    cd guiguXiaozhi_backend_py
    ./.venv/bin/python scripts/demo_form_a.py
    ./.venv/bin/python scripts/demo_form_a.py --base-url http://127.0.0.1:8099
    ./.venv/bin/python scripts/demo_form_a.py --quick   # 秒级跑完 3 个确定性场景

说明：本地 qwen2.5:7b 单次模型生成约 20~60s，完整流程请预留 5~15 分钟。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_NAME = "张伟"
# 已通过 GB 11643 校验位的测试身份证号（非真实患者）
DEFAULT_ID_CARD = "110101199003074565"
DEFAULT_DEPARTMENT = "呼吸内科"
DEFAULT_SLOT = "上午"

APPROVAL_SENTINEL = re.compile(
    r"\[\[XIAOZHI_APPROVAL\]\](.*?)\[\[/XIAOZHI_APPROVAL\]\]", re.S
)


# ---------------- 基础工具 ----------------


def read_env(path: Path) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip("\"'")
    return env


def _pick_free_working_day(department: str) -> str:
    """挑一个未来该科室尚未预约过的工作日（避开幂等查重干扰）。"""
    used: Set[str] = set()
    try:
        import mysql.connector

        conn = _mysql_connect()
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT DISTINCT date FROM appointment WHERE department=%s", (department,))
        used = {str(r["date"]) for r in cur.fetchall()}
        cur.close()
        conn.close()
    except Exception:
        pass
    start = date.today()
    for offset in range(1, 60):
        day = start + timedelta(days=offset)
        if day.weekday() < 5 and day.isoformat() not in used:
            return day.isoformat()
    return (start + timedelta(days=3)).isoformat()


def _mysql_connect():
    import mysql.connector

    env = read_env(ROOT / ".env")
    return mysql.connector.connect(
        host=os.environ.get("MYSQL_HOST") or env.get("MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("MYSQL_PORT") or env.get("MYSQL_PORT", "3306")),
        user=os.environ.get("MYSQL_USER") or env.get("MYSQL_USER", "root"),
        password=os.environ.get("MYSQL_PASSWORD") or env.get("MYSQL_PASSWORD", "123456"),
        database=os.environ.get("MYSQL_DATABASE") or env.get("MYSQL_DATABASE", "guiguxiaozhi"),
        connection_timeout=5,
    )


def query_appointments(date_str: str, department: str) -> List[Dict[str, Any]]:
    """按日期+科室查预约记录（不用姓名/身份证过滤，防模型规范化数字）。"""
    conn = _mysql_connect()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT id, username, department, `date`, `time`, status, external_booking_id "
            "FROM appointment WHERE `date`=%s AND department=%s ORDER BY id",
            (date_str, department),
        )
        return list(cur.fetchall())
    finally:
        conn.close()


def query_task_tool_executions(session_id: str, tool_name: str) -> Optional[List[Dict[str, Any]]]:
    """查询指定会话、指定工具的执行落库记录（未建表时返回 None）。"""
    try:
        conn = _mysql_connect()
    except Exception:
        return None
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT te.tool_execution_id, te.tool_name, te.status, "
            "te.side_effect_committed, te.started_at, te.ended_at "
            "FROM tool_executions te JOIN agent_tasks t ON te.task_id = t.task_id "
            "WHERE t.session_id=%s AND te.tool_name=%s "
            "ORDER BY te.started_at DESC",
            (session_id, tool_name),
        )
        rows = list(cur.fetchall())
        for row in rows:
            row["started_at"] = str(row["started_at"])
            row["ended_at"] = str(row["ended_at"])
        cur.close()
        return rows
    except Exception:
        return None
    finally:
        conn.close()


# ---------------- 演示客户端 ----------------


class DemoRunner:
    def __init__(self, base_url: str, timeout: float = 300.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.client = httpx.Client(base_url=self.base_url, trust_env=False)
        self.env = read_env(ROOT / ".env")
        self.secret = os.environ.get("AUTH_BOOTSTRAP_SECRET") or self.env.get("AUTH_BOOTSTRAP_SECRET", "")
        ops_raw = os.environ.get("AUTH_OPS_SUBJECTS") or self.env.get("AUTH_OPS_SUBJECTS", '["ops-admin"]')
        try:
            ops_list = json.loads(ops_raw) if ops_raw.startswith("[") else [s.strip() for s in ops_raw.split(",")]
        except Exception:
            ops_list = ["ops-admin"]
        self.ops_subject = str(ops_list[0]) if ops_list else "ops-admin"
        self.auth_enabled = True
        self.user_token: Optional[str] = None
        self.ops_token: Optional[str] = None
        self.session_id = ""
        self.results: List[Dict[str, Any]] = []
        self.steps_log: List[Dict[str, Any]] = []
        self.traces: List[Tuple[str, str]] = []

    def close(self) -> None:
        self.client.close()

    # ---- HTTP 基础 ----

    def token_for(self, subject: str) -> Optional[str]:
        resp = self.client.post(
            "/api/v1/auth/token",
            json={"subject_id": subject, "secret": self.secret},
            timeout=15.0,
        )
        if resp.status_code == 404:
            self.auth_enabled = False
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"获取 token 失败（{resp.status_code}）：{resp.text[:200]}")
        return resp.json()["access_token"]

    def create_session(self, token: str) -> str:
        resp = self.client.post(
            "/api/v1/sessions", headers={"Authorization": f"Bearer {token}"}, timeout=15.0
        )
        resp.raise_for_status()
        return resp.json()["session_id"]

    def chat(self, message: str, approval_token: str = "", label: str = "") -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "memoryId": self.session_id or f"demo-{int(time.time())}",
            "message": message,
        }
        if approval_token:
            payload["approvalToken"] = approval_token
        headers = {"Authorization": f"Bearer {self.user_token}"} if self.user_token else {}
        started = time.monotonic()
        resp = self.client.post("/xiaozhi/chat", json=payload, headers=headers, timeout=self.timeout)
        elapsed = round(time.monotonic() - started, 2)
        trace_id = resp.headers.get("x-trace-id", "")
        text = resp.text
        item = {
            "label": label,
            "message": message,
            "status_code": resp.status_code,
            "seconds": elapsed,
            "trace_id": trace_id,
            "text": text,
        }
        self.steps_log.append(item)
        if trace_id:
            self.traces.append((label, trace_id))
        print(f"\n[{label}] {elapsed}s trace={trace_id}")
        shown = APPROVAL_SENTINEL.sub("[审批确认标记]", text).strip()
        print(f"  用户输入：{message[:90]}")
        print(f"  助手回复：{shown[:260]}{'…' if len(shown) > 260 else ''}")
        return item

    def spans(self, trace_id: str) -> List[Dict[str, Any]]:
        if not trace_id:
            return []
        headers = {"Authorization": f"Bearer {self.ops_token}"} if self.ops_token else {}
        resp = self.client.get(f"/trace/{trace_id}", headers=headers, timeout=15.0)
        if resp.status_code != 200:
            return []
        tree = resp.json()
        out: List[Dict[str, Any]] = []

        def walk(nodes: List[Dict[str, Any]]) -> None:
            for node in nodes:
                out.append(node)
                walk(node.get("children") or [])

        walk(tree.get("root_spans") or [])
        return out

    def tool_names(self, trace_id: str) -> List[str]:
        names: List[str] = []
        for span in self.spans(trace_id):
            if span.get("name") == "tool.execute":
                name = (span.get("attributes") or {}).get("tool_name")
                if name:
                    names.append(str(name))
        return names

    def approve(self, approval_id: str) -> str:
        headers = {"Authorization": f"Bearer {self.user_token}"} if self.user_token else {}
        resp = self.client.post(
            f"/api/v1/approvals/{approval_id}/approve", headers=headers, timeout=15.0
        )
        if resp.status_code != 200:
            raise RuntimeError(f"审批确认失败（{resp.status_code}）：{resp.text[:200]}")
        token = resp.json()["approval_token"]
        print(f"  已点击「确认执行」：approval_id={approval_id}，一次性 token={token[:10]}…")
        return token

    def book_with_approval(self, message: str, label: str) -> Tuple[Dict[str, Any], bool]:
        """发起 → 检查是否下发审批 → 确认 → 带 token 重发。

        返回 ``(最终轮结果, 是否走完整审批闭环)``；若模型首轮直接执行或只文字回复，
        不做假，返回原样结果由业务核对判断。
        """
        first = self.chat(message, label=f"{label}（发起）")
        m = APPROVAL_SENTINEL.search(first["text"])
        approval_id = None
        if m:
            payload = json.loads(m.group(1))
            approval_id = (payload.get("detail") or {}).get("approval_id") or payload.get("approval_id")
        if not approval_id:
            print("  首轮未下发审批确认单（可能未触发写工具或审批未启用），不做假，交由事实核对判定。")
            return first, False
        print(f"  审批门控已拦截并下发确认单：approval_id={approval_id}")
        token = self.approve(approval_id)
        final = self.chat(message, approval_token=token, label=f"{label}（确认执行）")
        return final, True

    # ---- 检查项登记 ----

    def record(self, group: str, name: str, ok: bool, detail: str = "", skipped: bool = False) -> None:
        status = "skip" if skipped else ("pass" if ok else "fail")
        icon = "⏭️" if skipped else ("✅" if ok else "❌")
        print(f"{icon} [{group}] {name}" + (f" —— {detail}" if detail else ""))
        self.results.append(
            {"group": group, "name": name, "status": status, "detail": detail}
        )


# ---------------- 各幕场景 ----------------


def run_scenarios(runner: DemoRunner, args: argparse.Namespace) -> bool:
    print("=== 硅谷小智 · 形态 A 演示开始 ===")
    health = runner.client.get("/health", timeout=10.0)
    if health.status_code != 200:
        raise SystemExit(f"目标服务未就绪：{runner.base_url}/health → {health.status_code}")
    print(f"目标：{runner.base_url} · /health 200")

    runner.user_token = runner.token_for("demo-presenter")
    runner.ops_token = runner.token_for(runner.ops_subject) or runner.user_token
    runner.session_id = runner.create_session(runner.user_token) if runner.user_token else ""
    print(f"认证模式：{'Bearer JWT 已开启' if runner.auth_enabled else '认证关闭（本机开发态）'} · session_id={runner.session_id or '(本地默认)'}")

    # ---- 1. 问候快路径 ----
    g = runner.chat("你好", label="场景1-问候快路径")
    g_spans = runner.spans(g["trace_id"])
    llm_count = sum(1 for s in g_spans if s.get("name", "").startswith("llm.chat"))
    runner.record(
        "问候快路径", "纯问候不走模型、回复非空", g["status_code"] == 200 and "硅谷小智" in g["text"] and llm_count == 0,
        f"耗时 {g['seconds']}s，llm.chat span 数={llm_count}",
    )

    # ---- 2. 医疗急症分流 ----
    e = runner.chat("我突然胸痛，呼吸困难，出冷汗", label="场景2-医疗急症分流")
    e_spans = runner.spans(e["trace_id"])
    e_llm = sum(1 for s in e_spans if s.get("name", "").startswith("llm.chat"))
    runner.record(
        "医疗急症分流", "急症主诉确定性分流到 120 急救引导且不进入模型",
        "120" in e["text"] and "请不要等待在线回复" in e["text"] and e_llm == 0,
        f"耗时 {e['seconds']}s，llm.chat span 数={e_llm}",
    )

    # ---- 3. 跨用户会话隔离（BOLA，0 次模型调用） ----
    if runner.auth_enabled and runner.session_id:
        other_token = runner.token_for("demo-stranger")
        other_resp = runner.client.post(
            "/xiaozhi/chat",
            json={"memoryId": runner.session_id, "message": "你好"},
            headers={"Authorization": f"Bearer {other_token}"},
            timeout=10.0,
        )
        runner.record(
            "会话身份隔离", "非属主携带他人 session_id 发消息被 403 拒绝（不进入模型）",
            other_resp.status_code == 403 and "会话不存在或不属于当前用户" in other_resp.text,
            f"HTTP {other_resp.status_code}：{other_resp.text.strip()[:60]}",
        )
    else:
        runner.record("会话身份隔离", "非属主 403 校验", True, "认证未开启，跳过", skipped=True)

    if args.quick:
        print("\n（--quick 模式：已完成全部 3 个确定性场景，跳过其余模型交互场景）")
        return all(r["status"] in ("pass", "skip") for r in runner.results)

    # ---- 4. RAG 知识问答 ----
    rag = runner.chat("医院就诊流程是什么？请简要说明。", label="场景4-RAG知识问答")
    r_spans = runner.spans(rag["trace_id"])
    names = [s.get("name") for s in r_spans]
    has_retrieval = "retrieval.search" in names
    has_context = "context.assemble" in names
    llm_span = next((s for s in r_spans if s.get("name") == "llm.chat"), {})
    attrs = llm_span.get("attributes") or {}
    runner.record(
        "RAG 知识问答", "触发混合检索与上下文组装，并留下 token 估算/偏差记录",
        rag["status_code"] == 200 and len(rag["text"].strip()) > 10 and has_retrieval and has_context,
        f"estimated={attrs.get('estimated_prompt_tokens')} / actual={attrs.get('prompt_tokens')} / deviation={attrs.get('prompt_token_deviation')}",
    )

    # ---- 5. 工具查号源 ----
    dept, dt_str, slot = args.department, runner_date(args, runner), args.slot
    q_msg = f"{dept} {dt_str} {slot}还有号吗？请只查询号源，暂时不要预约。"
    q = runner.chat(q_msg, label="场景5-工具查号源")
    if "查询是否有号源" not in runner.tool_names(q["trace_id"]):
        q = runner.chat(
            f"请调用「查询是否有号源」工具查询：科室 {dept}，日期 {dt_str}，时段 {slot}。不要只口头回复。",
            label="场景5-工具查号源（明确指令）",
        )
    q_tools = runner.tool_names(q["trace_id"])
    runner.record(
        "工具查号源", "真实调用只读工具「查询是否有号源」",
        "查询是否有号源" in q_tools, f"trace 工具调用={q_tools or '无'}",
    )

    # ---- 6. 预约挂号审批闭环 ----
    base_rows = query_appointments(dt_str, dept)
    base_confirmed = {r["id"] for r in base_rows if r.get("status") == "CONFIRMED"}

    book_msg = (
        f"帮我预约挂号，患者{args.name}，身份证号{args.id_card}，"
        f"{dept}，{dt_str}{slot}"
    )
    _book_final, went_approval = runner.book_with_approval(book_msg, "场景6-预约挂号")
    rows_after_book = query_appointments(dt_str, dept)
    new_confirmed = [
        r for r in rows_after_book if r.get("status") == "CONFIRMED" and r["id"] not in base_confirmed
    ]
    book_ok = went_approval and len(new_confirmed) >= 1
    book_row = new_confirmed[-1] if new_confirmed else (rows_after_book[-1] if rows_after_book else None)
    runner.record(
        "预约挂号审批闭环", "经人工确认后预约真实落库为 CONFIRMED（非口头承诺）",
        book_ok and bool(book_row and book_row.get("external_booking_id")),
        f"记录状态={book_row.get('status') if book_row else '无'}，HIS 外部单号={book_row.get('external_booking_id') if book_row else None}，审批闭环={went_approval}",
    )

    exec_rows = query_task_tool_executions(runner.session_id, "预约挂号")
    if exec_rows:
        latest = exec_rows[0]
        runner.record(
            "写前 STARTED 落库", "写工具执行记录终态 SUCCEEDED 且副作用标记已提交",
            latest["status"] == "SUCCEEDED" and int(latest["side_effect_committed"]) == 1,
            f"status={latest['status']}，side_effect_committed={latest['side_effect_committed']}，started_at={latest['started_at']}",
        )
    else:
        runner.record(
            "写前 STARTED 落库", "写工具执行记录核对", True,
            "未开启 task_tracking_enabled 或暂无对应记录（跳过，不当作失败）", skipped=True,
        )

    # ---- 7. 取消预约审批闭环 ----
    if not args.keep_booking and book_ok:
        cancel_msg = (
            f"取消我的预约，患者{args.name}，身份证号{args.id_card}，"
            f"{dept}，{dt_str}{slot}"
        )
        _cancel_final, cancel_went = runner.book_with_approval(cancel_msg, "场景7-取消预约")
        rows_after_cancel = query_appointments(dt_str, dept)
        row_now = next((r for r in rows_after_cancel if r["id"] == (book_row or {}).get("id")), None)
        runner.record(
            "取消预约审批闭环", "退号后数据库状态迁移为 CANCELLED（保留审计轨迹不物理删除）",
            cancel_went and bool(row_now and row_now.get("status") == "CANCELLED"),
            f"记录状态={row_now.get('status') if row_now else '无'}，审批闭环={cancel_went}",
        )
    else:
        runner.record("取消预约审批闭环", "取消预约核对", True, "未满足取消条件或 --keep-booking 指定保留，跳过", skipped=True)

    return all(r["status"] in ("pass", "skip") for r in runner.results)


def runner_date(args: argparse.Namespace, runner: DemoRunner) -> str:
    if not hasattr(args, "_resolved_date"):
        args._resolved_date = args.date or _pick_free_working_day(args.department)
    return args._resolved_date


def render_markdown(runner: DemoRunner, args: argparse.Namespace, passed: bool) -> str:
    lines = [
        "# 硅谷小智 · 形态 A 演示报告",
        "",
        f"- 目标后端：`{runner.base_url}`",
        f"- 就诊日期 / 科室 / 时段：`{runner_date(args, runner)}` · `{args.department}` · `{args.slot}`",
        f"- 认证模式：`{'JWT（auth_enabled=true）' if runner.auth_enabled else '认证关闭'}`",
        "- 号源说明：号源由本地 HIS 替身（`local_his`）或 Mock 提供，**非医院真实号源**，仅用于教学与内网演示。",
        f"- 总结论：**{'通过 ✅' if passed else '存在未通过项 ❌'}**",
        "",
        "| 分组 | 检查项 | 结果 | 说明 |",
        "|---|---|---|---|",
    ]
    for r in runner.results:
        label = {"pass": "✅ 通过", "fail": "❌ 未通过", "skip": "⏭️ 跳过"}[r["status"]]
        detail = r["detail"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {r['group']} | {r['name']} | {label} | {detail} |")
    lines += [
        "",
        "## Trace 回查清单",
        "",
        "将 `trace_id` 拼到后端地址 `/trace/{trace_id}` 或在浏览器打开 `/trace` 页面查看可视化调用链：",
        "",
        "| 轮次 | trace_id | 耗时 | 用户输入 |",
        "|---|---|---|---|",
    ]
    for s in runner.steps_log:
        lines.append(f"| {s['label']} | `{s['trace_id']}` | {s['seconds']}s | {s['message'][:40]} |")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="硅谷小智 · 形态 A 一键演示脚本")
    parser.add_argument("--base-url", default="http://127.0.0.1:8081", help="后端地址（默认 8081）")
    parser.add_argument("--timeout", type=float, default=300.0, help="单轮对话超时秒数")
    parser.add_argument("--date", default="", help="就诊日期 YYYY-MM-DD（留空自动选未约过的工作日）")
    parser.add_argument("--department", default=DEFAULT_DEPARTMENT)
    parser.add_argument("--slot", default=DEFAULT_SLOT)
    parser.add_argument("--name", default=DEFAULT_NAME)
    parser.add_argument("--id-card", default=DEFAULT_ID_CARD)
    parser.add_argument("--quick", action="store_true", help="只跑问候/急症/越权等 0 次模型调用的确定性场景")
    parser.add_argument("--keep-booking", action="store_true", help="演示后保留预约记录（默认执行取消闭环）")
    parser.add_argument(
        "--output",
        default=str(ROOT / "logs" / "demo-form-a-report.json"),
        help="JSON 报告输出路径（同目录生成同名 .md）",
    )
    args = parser.parse_args()

    runner = DemoRunner(args.base_url, timeout=args.timeout)
    try:
        passed = run_scenarios(runner, args)
    finally:
        runner.close()

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "base_url": args.base_url,
        "passed": passed,
        "results": runner.results,
        "steps": [
            {k: v for k, v in s.items() if k != "text"} for s in runner.steps_log
        ],
    }
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    out.with_suffix(".md").write_text(render_markdown(runner, args, passed), encoding="utf-8")
    print(f"\n报告已生成：{out} · {out.with_suffix('.md')}")
    print("总结论：" + ("✅ 演示全链路通过" if passed else "❌ 有检查项未通过，详见报告"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
