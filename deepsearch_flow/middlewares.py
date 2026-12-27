# -*- coding: utf-8 -*-
"""4 道洋葱式中间件护栏（DeerFlow 2.2 瘦身精华）：
1. DanglingToolCallMiddleware — 发请求前补缺失工具回执，彻底防 HTTP 400
2. SubagentLimitMiddleware    — 代码硬限单轮并发上限 + 拔掉子代理 task() 防套娃
3. SummarizationMiddleware    — 保留最近 N 条原话，旧历史压进独立 summary_text
4. BudgetGuard                — 单题总步数 / 总工具调用 / 总耗时熔断
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from .config import GuardrailConfig, extract_token_usage
from .events import TraceEmitter


# ── 1. DanglingToolCallMiddleware ──
def repair_dangling_tool_calls(
    messages: list[BaseMessage],
    *,
    emitter: Optional[TraceEmitter] = None,
    agent: str = "lead",
    parent_id: str = "",
) -> tuple[list[BaseMessage], int]:
    """扫描消息链：凡 AIMessage 发出了 tool_calls 但缺少对应 ToolMessage 回执，就地补占位回执。"""
    repaired: list[BaseMessage] = []
    repaired_count = 0
    n = len(messages)
    i = 0

    while i < n:
        msg = messages[i]
        repaired.append(msg)
        if isinstance(msg, AIMessage) and msg.tool_calls:
            expected_ids: list[tuple[str, str]] = []
            for tc in msg.tool_calls:
                tc_id = str(tc.get("id") or "").strip()
                tc_name = str(tc.get("name") or "tool").strip()
                if tc_id:
                    expected_ids.append((tc_id, tc_name))

            seen_ids: set[str] = set()
            j = i + 1
            while j < n and isinstance(messages[j], ToolMessage):
                seen_ids.add(str(messages[j].tool_call_id or "").strip())
                repaired.append(messages[j])
                j += 1

            missing = [(tid, tname) for tid, tname in expected_ids if tid not in seen_ids]
            for tid, tname in missing:
                repaired.append(
                    ToolMessage(
                        tool_call_id=tid,
                        name=tname,
                        content=f"[middleware:DanglingToolCall] 工具 `{tname}` 上轮未完成或被中断，已自动补回执。",
                    )
                )
                repaired_count += 1
            i = j
            continue
        i += 1

    if repaired_count > 0 and emitter is not None:
        emitter.emit(
            "middleware_repair",
            parent_id=parent_id,
            agent=agent,
            title=f"DanglingToolCall 修复 {repaired_count} 个悬空工具调用",
            status="warn",
            data={"repaired_count": repaired_count},
        )
    return repaired, repaired_count


# ── 2. SubagentLimitMiddleware ──
@dataclass
class SubagentLimitResult:
    kept_task_calls: list[dict[str, Any]]
    dropped_task_calls: list[dict[str, Any]]
    other_calls: list[dict[str, Any]]


def enforce_subagent_limit(
    tool_calls: list[dict[str, Any]],
    *,
    max_concurrency: int,
    max_explorers: Optional[int] = None,
    allow_task_tool: bool = True,
    emitter: Optional[TraceEmitter] = None,
    agent: str = "lead",
    parent_id: str = "",
) -> SubagentLimitResult:
    """代码级硬限流：超并发（或单轮超额宽搜 explorer）直接截断；若 allow_task_tool=False（子代理内），彻底禁止套娃。"""
    task_calls = [tc for tc in tool_calls if tc.get("name") == "task"]
    other_calls = [tc for tc in tool_calls if tc.get("name") != "task"]

    if not allow_task_tool:
        if task_calls and emitter is not None:
            emitter.emit(
                "middleware_block",
                parent_id=parent_id,
                agent=agent,
                title=f"SubagentLimit 拦截子代理套娃调用 ({len(task_calls)} 条)",
                status="warn",
                data={"reason": "recursive_spawn_forbidden", "dropped": len(task_calls)},
            )
        return SubagentLimitResult(kept_task_calls=[], dropped_task_calls=task_calls, other_calls=other_calls)

    limit = max(1, max_concurrency)
    exp_limit = max(1, max_explorers) if max_explorers is not None else None
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    exp_kept = 0
    exp_dropped = 0
    for tc in task_calls:
        atype = str((tc.get("args") or {}).get("agent_type") or "explorer")
        is_exp = atype != "verifier"
        if len(kept) >= limit:
            dropped.append(tc)
        elif is_exp and exp_limit is not None and exp_kept >= exp_limit:
            dropped.append(tc)
            exp_dropped += 1
        else:
            kept.append(tc)
            if is_exp:
                exp_kept += 1
    if dropped and emitter is not None:
        title = (
            f"SubagentLimit 截断超额并发 ({len(kept)} 保留 / {len(dropped)} 拦截"
            + (f"，含单轮限 {exp_limit} 个 explorer 拦 {exp_dropped} 个" if exp_dropped else "")
            + ")"
        )
        emitter.emit(
            "middleware_block",
            parent_id=parent_id,
            agent=agent,
            title=title,
            status="warn",
            data={"max_concurrency": limit, "max_explorers": exp_limit, "kept": len(kept), "dropped": len(dropped), "explorer_dropped": exp_dropped},
        )
    return SubagentLimitResult(kept_task_calls=kept, dropped_task_calls=dropped, other_calls=other_calls)


def strip_task_tool(tools: list[Any]) -> list[Any]:
    """物理移除子代理工具表里的 task() 工具，从根源消除递归套娃。"""
    return [t for t in tools if getattr(t, "name", "") != "task"]


# ── 3. SummarizationMiddleware ──
SUMMARIZE_PROMPT = """请把下面较早的执行对话压缩为简洁、高保真的阶段摘要（写入 summary_text），供后续推理延续。
规则：
1) 保留所有已实证的关键事实、实体名、别名（如中文/英文/港台译名）、年份与引用 ID（[C#]）。
2) 保留已尝试过但失败的方向及原因（特别是搜索报错 source_errors 与被淘汰候选的原因）。
3) 去掉网页长原文、重复查询和寒暄。
4) 不超过 500 字，直接用分条要点输出。

已有摘要：
{existing_summary}

待压缩的较早消息：
{chunk}"""


def _estimate_chars(messages: list[BaseMessage]) -> int:
    return sum(len(str(getattr(m, "content", "") or "")) for m in messages)


def _format_messages_for_summary(messages: list[BaseMessage]) -> str:
    lines: list[str] = []
    for m in messages:
        role = getattr(m, "type", "msg")
        content = str(getattr(m, "content", "") or "").strip()
        if len(content) > 800:
            content = content[:800] + "…"
        if isinstance(m, AIMessage) and m.tool_calls:
            names = ", ".join(str(tc.get("name", "?")) for tc in m.tool_calls)
            lines.append(f"[{role}:tools={names}] {content}")
        else:
            lines.append(f"[{role}] {content}")
    return "\n".join(lines)


async def maybe_summarize_messages(
    messages: list[BaseMessage],
    *,
    existing_summary: str,
    cfg: GuardrailConfig,
    flash_llm: Any,
    token_sink: Optional[Any] = None,
    emitter: Optional[TraceEmitter] = None,
    agent: str = "lead",
    parent_id: str = "",
) -> tuple[list[BaseMessage], str, bool]:
    """当消息条数或字符数超阈值时，把旧消息压进独立 summary_text，仅保留最近 N 条原话。"""
    should_trigger = (
        len(messages) > cfg.summarize_trigger_messages
        or _estimate_chars(messages) > cfg.summarize_char_budget
    )
    if not should_trigger or len(messages) <= cfg.summarize_keep_recent:
        return messages, existing_summary, False

    cut = len(messages) - cfg.summarize_keep_recent
    # 确保不把 ToolMessage 与对应的 AIMessage 切裂
    while cut > 0 and isinstance(messages[cut], ToolMessage):
        cut -= 1
    if cut <= 0:
        return messages, existing_summary, False

    old_chunk = messages[:cut]
    recent = messages[cut:]
    prompt = SUMMARIZE_PROMPT.format(
        existing_summary=existing_summary.strip() or "（无）",
        chunk=_format_messages_for_summary(old_chunk),
    )

    new_summary = existing_summary
    t0 = time.perf_counter()
    try:
        resp = await flash_llm.ainvoke([HumanMessage(content=prompt)])
        if token_sink is not None:
            token_sink(extract_token_usage(resp))
        candidate = str(getattr(resp, "content", "") or "").strip()
        if candidate:
            new_summary = candidate
    except Exception:
        # 压缩模型失败时做确定性兜底摘要，绝不阻断主流程
        fallback_bits = _format_messages_for_summary(old_chunk).splitlines()[:12]
        merged = ((existing_summary + "\n") if existing_summary else "") + "\n".join(fallback_bits)
        new_summary = merged[-2400:]

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    if emitter is not None:
        emitter.emit(
            "middleware_summarize",
            parent_id=parent_id,
            agent=agent,
            title=f"Summarization 压缩 {len(old_chunk)} 条旧消息 → summary_text",
            status="ok",
            elapsed_ms=elapsed_ms,
            data={
                "compacted_messages": len(old_chunk),
                "kept_recent": len(recent),
                "summary_preview": new_summary[:400],
            },
        )
    return recent, new_summary, True


# ── 4. BudgetGuard ──
class BudgetGuard:
    """单题总预算熔断器：防止死循环烧钱或超时失控。"""

    def __init__(self, cfg: GuardrailConfig, start_perf: Optional[float] = None):
        self.cfg = cfg
        self.start_perf = start_perf if start_perf is not None else time.perf_counter()
        self.lead_steps = 0
        self.tool_calls = 0

    @property
    def elapsed_s(self) -> float:
        return time.perf_counter() - self.start_perf

    def check(self) -> tuple[bool, str]:
        if self.lead_steps >= self.cfg.max_total_steps:
            return False, f"lead_steps_exceeded({self.lead_steps}/{self.cfg.max_total_steps})"
        if self.tool_calls >= self.cfg.max_total_tool_calls:
            return False, f"tool_calls_exceeded({self.tool_calls}/{self.cfg.max_total_tool_calls})"
        if self.elapsed_s >= self.cfg.max_total_seconds:
            return False, f"wall_time_exceeded({self.elapsed_s:.1f}s/{self.cfg.max_total_seconds:.0f}s)"
        return True, "ok"

    def consume_step(self) -> None:
        self.lead_steps += 1

    def consume_tools(self, count: int = 1) -> None:
        self.tool_calls += max(0, count)

    def remaining_seconds(self) -> float:
        return max(1.0, self.cfg.max_total_seconds - self.elapsed_s)

    def snapshot(self) -> dict[str, Any]:
        return {
            "lead_steps": self.lead_steps,
            "max_total_steps": self.cfg.max_total_steps,
            "tool_calls": self.tool_calls,
            "max_total_tool_calls": self.cfg.max_total_tool_calls,
            "elapsed_s": round(self.elapsed_s, 1),
            "max_total_seconds": self.cfg.max_total_seconds,
        }
