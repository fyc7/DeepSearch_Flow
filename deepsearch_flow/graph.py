# -*- coding: utf-8 -*-
"""DeepSearch_Flow 核心 LangGraph 主图（混合式调度）：
START → brief_plan → lead_agent ⇄ lead_tools (并发 task() + load_skill) → finalize_answer → END

设计原则：
- Lead Agent 不直接塞进几十页网页原文，而是通过 task() 在隔离隔间里派 explorer / verifier 干活
- 每次调用 Lead 模型前依次过洋葱中间件：BudgetGuard → Summarization → DanglingToolCall
- 每轮结束后自动落盘分层 JSON 检查点，支持从任意步断点续跑
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Literal, Optional, TypedDict

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    messages_from_dict,
    messages_to_dict,
)
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph

from .config import FlowConfig, extract_token_usage
from .events import TraceEmitter
from .middlewares import (
    BudgetGuard,
    enforce_subagent_limit,
    maybe_summarize_messages,
    repair_dangling_tool_calls,
)
from .schemas import ResearchBrief, SubagentResult, TokenTotals
from .skills import SkillRegistry
from .subagents import run_subagent
from .tools.citations import CitationRegistry
from .workspace import RunWorkspace


class FlowState(TypedDict, total=False):
    question: str
    brief: dict[str, Any]
    messages: list[BaseMessage]
    summary_text: str
    known_aliases: dict[str, list[str]]
    subagent_results: list[dict[str, Any]]
    final_answer: str
    rationale: str
    citation_ids: list[str]
    done: bool
    budget_reason: str
    lead_round: int


BRIEF_PROMPT = """你是资深多跳信息检索架构师。请在开查前写一份极简“研究简报”（供后续 Lead Agent 动态调度用，不要写死不可更改的流程）。

问题：{question}

严格只输出 JSON 对象（不要 markdown 代码块）：
{{
  "core_question": "一句话重述最终要找什么",
  "answer_format": "短客观答案格式要求",
  "hard_constraints": ["硬约束1", "硬约束2"],
  "initial_clues": ["已知突破口线索1", "线索2"],
  "plan_steps": ["软步骤1（如确认实体A）", "软步骤2", "软步骤3"],
  "done_criteria": ["什么证据齐了才能交卷"]
}}"""

LEAD_SYSTEM = """你是 DeepSearch_Flow 的 **Lead Agent（研究总控）**。
你的目标是用尽可能精准、可核验的方式找到**唯一短客观答案**并附真实引用 ID。

你的工作方式：
1. **规划指导但不死板**：参考下方“研究简报”，执行中遇到新线索或别名差异时随时调整。
2. **善用两类子代理（调用 `task` 工具，单轮最多并发 {max_conc} 个）**：
   - `explorer`：宽搜、枚举候选、发现跨地区/中英文/早期译名别名。
   - `verifier`：一次只核验一个候选或交叉关系，逐条对照硬约束并做反向别名核验。
   - `context_mode`：一般传 `"isolated"`（把必要线索直接写进 instruction）；前序背景较长时传 `"snapshot"`（自动附精简摘要与已知别名）。
3. **不要因为单一候选看似合理就提前停**：只要有多种可能，并发派 `verifier` 独立验证。
4. **注意 `source_errors`**：如果子代理提示搜索源报错导致 0 条，换关键词或换语种重派，不要当作“不存在”。
5. **交卷条件**：当且仅当核心候选经过 `verifier` 核验为 `supported` 且关键事实绑定了 `[C#]` 引用时，调用 `submit_answer` 提交极简短答案。

{skill_index}

=== 研究简报 ===
{brief_json}

=== 阶段摘要（summary_text）===
{summary_text}

=== 已知实证别名 ===
{aliases_json}

=== 已登记引用索引（仅列 ID 与标题）===
{citation_index}"""

FINALIZE_PROMPT = """请根据以下全部已收集证据与核验结果，输出最终短客观答案（不要废话）。
问题：{question}
答案格式：{answer_format}
阶段摘要：{summary_text}
子代理结果汇总：{subagent_summary}
可用引用清单：
{citations_text}

规则：
1) 严格遵循题目要求的语言与极简短答案格式（例如只写公司名、游戏名、年份或英文名，不要写整段解释）。
2) `citation_ids` 只填真正支撑最终答案的引用 ID（如 ["C1", "C3"]），严禁编造不存在的 ID。
严格只输出 JSON：
{{"final_answer": "...", "rationale": "简洁中文证据链说明", "citation_ids": ["C1"]}}"""


def _parse_json_dict(raw: str) -> Optional[dict]:
    cleaned = (raw or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


@tool("task")
def task_schema_tool(
    agent_type: Literal["explorer", "verifier"],
    instruction: str,
    context_mode: Literal["isolated", "snapshot"] = "isolated",
    focus_entity: str = "",
) -> str:
    """派生一个隔离上下文的子代理执行检索或核验。agent_type 为 explorer 或 verifier。"""
    return ""


@tool("load_skill")
def load_skill_schema_tool(name: str) -> str:
    """按需加载 SKILL.md 详细策略（可选：deep_search / verify_entity）。"""
    return ""


@tool("submit_answer")
def submit_answer_schema_tool(final_answer: str, rationale: str, citation_ids: list[str]) -> str:
    """核验通过后提交最终极简短答案、中文证据链及引用 ID 列表。"""
    return ""


def serialize_checkpoint_state(
    state: FlowState,
    *,
    citations: CitationRegistry,
    budget: BudgetGuard,
    tokens: TokenTotals,
    dangling_repairs: int,
    source_error_events: int,
    next_node: str,
) -> dict[str, Any]:
    return {
        "next_node": next_node,
        "question": state.get("question", ""),
        "brief": state.get("brief") or {},
        "messages": messages_to_dict(state.get("messages") or []),
        "summary_text": state.get("summary_text", ""),
        "known_aliases": state.get("known_aliases") or {},
        "subagent_results": state.get("subagent_results") or [],
        "final_answer": state.get("final_answer", ""),
        "rationale": state.get("rationale", ""),
        "citation_ids": state.get("citation_ids") or [],
        "done": bool(state.get("done", False)),
        "budget_reason": state.get("budget_reason", ""),
        "lead_round": int(state.get("lead_round", 0)),
        "citations": citations.dump(),
        "budget": budget.snapshot(),
        "tokens": tokens.model_dump(),
        "dangling_repairs": dangling_repairs,
        "source_error_events": source_error_events,
    }


def build_flow_runtime(
    *,
    cfg: FlowConfig,
    lead_llm: Any,
    flash_llm: Any,
    searcher: Any,
    fetcher: Any,
    skills: SkillRegistry,
    citations: CitationRegistry,
    workspace: RunWorkspace,
    emitter: TraceEmitter,
    budget: BudgetGuard,
    tokens: TokenTotals,
    cancel_event: Optional[asyncio.Event] = None,
    resume_from_node: str = "brief_plan",
):
    """组装 LangGraph 主图，并返回 (compiled_graph, metrics_dict)。"""
    metrics: dict[str, int] = {"dangling_repairs": 0, "source_error_events": 0, "subagent_runs": 0}
    lead_tools_schema = [task_schema_tool, load_skill_schema_tool, submit_answer_schema_tool]
    lead_with_tools = lead_llm.bind_tools(lead_tools_schema)

    def _add_tokens(usage: dict[str, int]) -> None:
        tokens.add(usage)

    def _checkpoint(step_name: str, state: FlowState, next_node: str) -> None:
        payload = serialize_checkpoint_state(
            state,
            citations=citations,
            budget=budget,
            tokens=tokens,
            dangling_repairs=metrics["dangling_repairs"],
            source_error_events=metrics["source_error_events"],
            next_node=next_node,
        )
        workspace.save_checkpoint(step_name, payload)
        emitter.emit(
            "checkpoint",
            parent_id="lead",
            agent="system",
            title=f"已落盘断点: {step_name}",
            status="muted",
            data={"step": step_name, "next_node": next_node},
        )

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("user_stopped")

    async def brief_plan_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        t0 = time.perf_counter()
        question = state["question"]
        emitter.emit("node_start", span_id="brief_plan", agent="lead", title="生成研究简报（软任务清单）", status="running")
        resp = await lead_llm.ainvoke([HumanMessage(content=BRIEF_PROMPT.format(question=question))])
        _add_tokens(extract_token_usage(resp))
        raw = str(getattr(resp, "content", "") or "")
        parsed = _parse_json_dict(raw) or {}
        brief = ResearchBrief(
            core_question=str(parsed.get("core_question") or question),
            answer_format=str(parsed.get("answer_format") or "短客观答案"),
            hard_constraints=[str(x) for x in (parsed.get("hard_constraints") or [])],
            initial_clues=[str(x) for x in (parsed.get("initial_clues") or [])],
            plan_steps=[str(x) for x in (parsed.get("plan_steps") or [])],
            done_criteria=[str(x) for x in (parsed.get("done_criteria") or [])],
        )
        msgs: list[BaseMessage] = [HumanMessage(content=f"请研究并给出以下问题的唯一短客观答案：\n{question}")]
        out: dict[str, Any] = {
            "brief": brief.model_dump(),
            "messages": msgs,
            "summary_text": "",
            "known_aliases": {},
            "subagent_results": [],
            "lead_round": 0,
            "done": False,
        }
        emitter.emit(
            "node_end",
            span_id="brief_plan",
            agent="lead",
            title="研究简报完成",
            status="ok",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data=brief.model_dump(),
        )
        merged = {**state, **out}
        _checkpoint("01_after_brief", merged, next_node="lead_agent")
        return out

    async def lead_agent_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        ok, reason = budget.check()
        if not ok:
            emitter.emit(
                "middleware_block",
                parent_id="lead",
                agent="lead",
                title=f"BudgetGuard 触发熔断：{reason}",
                status="warn",
                data=budget.snapshot(),
            )
            return {"done": True, "budget_reason": reason}

        budget.consume_step()
        round_no = int(state.get("lead_round", 0)) + 1
        span_id = f"lead_r{round_no}"
        t0 = time.perf_counter()

        messages = list(state.get("messages") or [])
        summary_text = state.get("summary_text") or ""

        # 洋葱中间件 ①：SummarizationMiddleware
        messages, summary_text, _ = await maybe_summarize_messages(
            messages,
            existing_summary=summary_text,
            cfg=cfg.guardrails,
            flash_llm=flash_llm,
            token_sink=_add_tokens,
            emitter=emitter,
            agent="lead",
            parent_id=span_id,
        )
        # 洋葱中间件 ②：DanglingToolCallMiddleware
        messages, repaired = repair_dangling_tool_calls(
            messages, emitter=emitter, agent="lead", parent_id=span_id
        )
        metrics["dangling_repairs"] += repaired

        cit_lines = [f"- [{c.id}] {'✓' if c.verified else '·'} {c.title or c.url[:48]}" for c in citations.all_records()[-24:]]
        sys_msg = SystemMessage(
            content=LEAD_SYSTEM.format(
                max_conc=cfg.guardrails.max_subagent_concurrency,
                skill_index=skills.render_index_prompt(),
                brief_json=json.dumps(state.get("brief") or {}, ensure_ascii=False, indent=2),
                summary_text=summary_text or "（暂无）",
                aliases_json=json.dumps(state.get("known_aliases") or {}, ensure_ascii=False),
                citation_index="\n".join(cit_lines) or "（暂无引用）",
            )
        )
        resp = await lead_with_tools.ainvoke([sys_msg] + messages)
        _add_tokens(extract_token_usage(resp))
        messages.append(resp)

        tcs = getattr(resp, "tool_calls", None) or []
        emitter.emit(
            "lead_turn",
            span_id=span_id,
            parent_id="lead",
            agent="lead",
            title=f"Lead 第 {round_no} 轮决策" + (f" · 调用 {len(tcs)} 个工具" if tcs else " · 结束循环"),
            status="ok",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data={
                "round": round_no,
                "content": str(getattr(resp, "content", "") or "")[:1000],
                "tool_calls": [{"name": tc.get("name"), "args": tc.get("args")} for tc in tcs],
                "budget": budget.snapshot(),
            },
        )
        return {
            "messages": messages,
            "summary_text": summary_text,
            "lead_round": round_no,
            "done": not bool(tcs),
        }

    async def lead_tools_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        messages = list(state.get("messages") or [])
        if not messages or not isinstance(messages[-1], AIMessage):
            return {"done": True}
        last_ai: AIMessage = messages[-1]
        tcs = list(last_ai.tool_calls or [])
        if not tcs:
            return {"done": True}

        round_no = int(state.get("lead_round", 1))
        span_id = f"lead_r{round_no}"
        # 洋葱中间件 ③：SubagentLimitMiddleware（硬截断单轮并发上限）
        limited = enforce_subagent_limit(
            tcs,
            max_concurrency=cfg.guardrails.max_subagent_concurrency,
            allow_task_tool=True,
            emitter=emitter,
            agent="lead",
            parent_id=span_id,
        )

        new_tool_msgs: list[ToolMessage] = []
        done_flag = False
        final_answer = state.get("final_answer", "")
        rationale = state.get("rationale", "")
        citation_ids = list(state.get("citation_ids") or [])
        known_aliases = {k: list(v) for k, v in (state.get("known_aliases") or {}).items()}
        sub_results = list(state.get("subagent_results") or [])

        # 先处理非 task 工具（load_skill / submit_answer）
        for tc in limited.other_calls:
            name = str(tc.get("name") or "")
            tc_id = str(tc.get("id") or f"tc_{name}")
            args = tc.get("args") or {}
            if name == "load_skill":
                skill_name = str(args.get("name") or "")
                content = skills.load_skill(skill_name)
                emitter.emit(
                    "skill_load",
                    span_id=f"{span_id}_skill_{skill_name}",
                    parent_id=span_id,
                    agent="lead",
                    title=f"Lead 按需加载 SKILL: {skill_name}",
                    status="ok" if content else "warn",
                    data={"skill": skill_name, "loaded": bool(content)},
                )
                new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=content or f"未找到技能: {skill_name}"))
            elif name == "submit_answer":
                final_answer = str(args.get("final_answer") or "").strip()
                rationale = str(args.get("rationale") or "").strip()
                citation_ids = [str(c).strip() for c in (args.get("citation_ids") or []) if str(c).strip()]
                done_flag = True
                new_tool_msgs.append(
                    ToolMessage(
                        tool_call_id=tc_id,
                        name=name,
                        content=json.dumps({"accepted": True, "final_answer": final_answer}, ensure_ascii=False),
                    )
                )
            else:
                new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=f"未知工具: {name}"))

        # 为被并发限流拦截的 task() 补清晰回执，防止悬空工具调用
        for tc in limited.dropped_task_calls:
            tc_id = str(tc.get("id") or "dropped_task")
            new_tool_msgs.append(
                ToolMessage(
                    tool_call_id=tc_id,
                    name="task",
                    content=(
                        f"[middleware:SubagentLimit] 单轮最多并发 {cfg.guardrails.max_subagent_concurrency} 个子代理，"
                        "本条调用已暂缓。请先吸收本轮返回结果，如有需要下一轮再派。"
                    ),
                )
            )

        # 并发执行保留的 explorer / verifier 子代理
        brief_obj = ResearchBrief.model_validate(state.get("brief") or {})
        if limited.kept_task_calls:
            async def _spawn(idx: int, tc: dict[str, Any]) -> tuple[str, SubagentResult]:
                tc_id = str(tc.get("id") or f"task_{round_no}_{idx}")
                args = tc.get("args") or {}
                atype = args.get("agent_type")
                if atype not in ("explorer", "verifier"):
                    atype = "explorer"
                cmode = args.get("context_mode")
                if cmode not in ("isolated", "snapshot"):
                    cmode = "isolated"
                budget.consume_tools(1)
                res = await run_subagent(
                    task_id=f"r{round_no}_s{idx}_{atype[:3]}",
                    agent_type=atype,
                    instruction=str(args.get("instruction") or ""),
                    context_mode=cmode,
                    focus_entity=str(args.get("focus_entity") or ""),
                    question=state["question"],
                    brief=brief_obj,
                    snapshot_summary=state.get("summary_text") or "",
                    known_aliases=known_aliases,
                    cfg=cfg,
                    flash_llm=flash_llm,
                    searcher=searcher,
                    fetcher=fetcher,
                    skills=skills,
                    citations=citations,
                    workspace=workspace,
                    emitter=emitter,
                    budget=budget,
                    token_sink=_add_tokens,
                    cancel_event=cancel_event,
                )
                return tc_id, res

            spawned = await asyncio.gather(
                *(_spawn(i, tc) for i, tc in enumerate(limited.kept_task_calls, start=1)),
                return_exceptions=True,
            )
            for item in spawned:
                if isinstance(item, Exception):
                    continue
                tc_id, res = item
                metrics["subagent_runs"] += 1
                if res.source_errors:
                    metrics["source_error_events"] += len(res.source_errors)
                for k, vals in res.aliases.items():
                    dst = known_aliases.setdefault(k, [])
                    for v in vals:
                        if v not in dst:
                            dst.append(v)
                sub_results.append(res.model_dump())
                new_tool_msgs.append(
                    ToolMessage(
                        tool_call_id=tc_id,
                        name="task",
                        content=res.model_dump_json(ensure_ascii=False),
                    )
                )

        messages.extend(new_tool_msgs)
        out: dict[str, Any] = {
            "messages": messages,
            "known_aliases": known_aliases,
            "subagent_results": sub_results,
            "done": done_flag,
            "final_answer": final_answer,
            "rationale": rationale,
            "citation_ids": citation_ids,
        }
        _checkpoint(f"{round_no + 1:02d}_after_lead_r{round_no}", {**state, **out}, next_node="finalize_answer" if done_flag else "lead_agent")
        return out

    async def finalize_answer_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        if state.get("final_answer"):
            return {
                "final_answer": state["final_answer"],
                "rationale": state.get("rationale", ""),
                "citation_ids": state.get("citation_ids") or [],
            }
        t0 = time.perf_counter()
        emitter.emit("node_start", span_id="finalize", agent="lead", title="综合证据并输出最终短答案", status="running")
        brief_obj = ResearchBrief.model_validate(state.get("brief") or {})
        sub_digest = [
            {
                "task_id": r.get("task_id"),
                "agent_type": r.get("agent_type"),
                "status": r.get("status"),
                "verdict": r.get("verdict"),
                "candidates": r.get("candidates"),
                "summary": str(r.get("summary") or "")[:300],
                "citation_ids": r.get("citation_ids"),
            }
            for r in (state.get("subagent_results") or [])[-12:]
        ]
        cit_text = "\n".join(
            f"[{c.id}] {'✓' if c.verified else '·'} {c.title} | {c.url} | {c.quote[:160]}"
            for c in citations.all_records()
        ) or "（无引用）"
        prompt = FINALIZE_PROMPT.format(
            question=state["question"],
            answer_format=brief_obj.answer_format,
            summary_text=state.get("summary_text") or "（无）",
            subagent_summary=json.dumps(sub_digest, ensure_ascii=False, indent=2),
            citations_text=cit_text,
        )
        resp = await lead_llm.ainvoke([HumanMessage(content=prompt)])
        _add_tokens(extract_token_usage(resp))
        obj = _parse_json_dict(str(getattr(resp, "content", "") or "")) or {}
        ans = str(obj.get("final_answer") or "").strip()
        rat = str(obj.get("rationale") or "").strip()
        cids = [str(c).strip() for c in (obj.get("citation_ids") or []) if str(c).strip()]
        emitter.emit(
            "node_end",
            span_id="finalize",
            agent="lead",
            title=f"最终结论: {ans[:40] or '（空）'}",
            status="ok" if ans else "warn",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data={"final_answer": ans, "rationale": rat, "citation_ids": cids},
        )
        return {"final_answer": ans, "rationale": rat, "citation_ids": cids}

    def _route_after_lead(state: FlowState) -> str:
        if state.get("done"):
            return "finalize_answer"
        msgs = state.get("messages") or []
        if msgs and isinstance(msgs[-1], AIMessage) and msgs[-1].tool_calls:
            return "lead_tools"
        return "finalize_answer"

    def _route_after_tools(state: FlowState) -> str:
        return "finalize_answer" if state.get("done") else "lead_agent"

    g = StateGraph(FlowState)
    g.add_node("brief_plan", brief_plan_node)
    g.add_node("lead_agent", lead_agent_node)
    g.add_node("lead_tools", lead_tools_node)
    g.add_node("finalize_answer", finalize_answer_node)

    entry = resume_from_node if resume_from_node in ("brief_plan", "lead_agent", "lead_tools", "finalize_answer") else "brief_plan"
    g.add_edge(START, entry)
    g.add_edge("brief_plan", "lead_agent")
    g.add_conditional_edges("lead_agent", _route_after_lead, {"lead_tools": "lead_tools", "finalize_answer": "finalize_answer"})
    g.add_conditional_edges("lead_tools", _route_after_tools, {"lead_agent": "lead_agent", "finalize_answer": "finalize_answer"})
    g.add_edge("finalize_answer", END)
    return g.compile(), metrics


def restore_state_from_checkpoint(cp: dict[str, Any]) -> FlowState:
    return FlowState(
        question=cp.get("question", ""),
        brief=cp.get("brief") or {},
        messages=messages_from_dict(cp.get("messages") or []),
        summary_text=cp.get("summary_text", ""),
        known_aliases=cp.get("known_aliases") or {},
        subagent_results=cp.get("subagent_results") or [],
        final_answer=cp.get("final_answer", ""),
        rationale=cp.get("rationale", ""),
        citation_ids=cp.get("citation_ids") or [],
        done=bool(cp.get("done", False)),
        budget_reason=cp.get("budget_reason", ""),
        lead_round=int(cp.get("lead_round", 0)),
    )
