# -*- coding: utf-8 -*-
"""DeepSearch_Flow 核心 LangGraph 主图（v0.2.0）：
- 事务式临时简报副本（Copy-on-Write）：
  * 仅在多次尝试或出现冲突后允许 propose_brief_draft 创建临时副本（支持同时质疑多个假设点）
  * 派子代理带 draft_id 验证，拿到实证引用后才允许 commit_brief_draft 写回主简报（version+1），否则 discard_brief_draft 丢弃
- 代码级「证据链完备性门禁」：
  * submit_answer 必须提交逐条硬约束核对表（constraint_checklist），全部 verified 且引用 ID 真实存在才放行
  * 预算有余时缺链直接拒收退回 Lead；预算耗尽收口时严禁硬凑，诚实标记 chain_complete=False 及断链缺口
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
from .schemas import BriefDraft, ConstraintCheck, ResearchBrief, SubagentResult, TokenTotals
from .skills import SkillRegistry
from .subagents import run_subagent
from .tools.citations import CitationRegistry
from .workspace import RunWorkspace


class FlowState(TypedDict, total=False):
    question: str
    brief: dict[str, Any]
    brief_drafts: list[dict[str, Any]]
    messages: list[BaseMessage]
    summary_text: str
    known_aliases: dict[str, list[str]]
    subagent_results: list[dict[str, Any]]
    final_answer: str
    rationale: str
    citation_ids: list[str]
    constraint_checklist: list[dict[str, Any]]
    chain_complete: bool
    done: bool
    budget_reason: str
    lead_round: int
    stagnant_rounds: int
    last_progress_sig: str


BRIEF_PROMPT = """你是资深多跳信息检索架构师。请在开查前写一份极简“初始研究简报”（其中的每条拆解均视为**可被下游实证推翻的初始假设**，避免过早把宽泛描述窄化成单一特例）。

问题：{question}

严格只输出 JSON 对象（不要 markdown 代码块）：
{{
  "core_question": "一句话重述最终要找什么",
  "answer_format": "短客观答案格式要求",
  "hard_constraints": ["硬约束1（忠实保留原题表述，不私自窄化）", "硬约束2"],
  "initial_clues": ["已知突破口线索1", "线索2"],
  "plan_steps": ["初始假设步骤1", "初始假设步骤2", "初始假设步骤3"],
  "done_criteria": ["全部硬约束均有原文引用实证闭合"]
}}"""

LEAD_SYSTEM = """你是 DeepSearch_Flow 的 **Lead Agent（研究总控）**。
你的目标是用可核验的完整证据链找到**唯一短客观答案**。

你的 6 条核心工作原则：
1. **一切中间输出均可被质疑**：研究简报只是初始假设，不是圣旨。
2. **解耦未证实前提（双向独立枚举，再交叉对撞）**：派发子代理查某一端实体时，**只传该端已证实的硬约束**，不要把另一端尚未闭环的猜测词绑死在指令里；若已拿到多个候选列表，下一轮优先深挖最有特征的候选或按属性收窄，不要反复重查旧方向。
3. **两类专职子代理（调用 `task`，单轮最多并发 {max_conc} 个；每个子代理自带搜索配额）**：
   - `explorer`：宽搜、枚举候选、收集跨语种/跨地区实证别名。
   - `verifier`：当已有候选满足**多项强约束**时，**优先派 `verifier` 做反向核验**（假设它就是答案，逐条对照原题全部硬约束；若某条冲突，判断是候选错还是上游简报假设错）。
   - `context_mode`：默认 `"isolated"`；前序背景较复杂时用 `"snapshot"`。
4. **停滞时优先“换思路”，而非强行质疑前提**：若连续多轮未产生新突破，先切换解题方向（例如从另一条独立线索反向切入、放宽/换语种检索、优先深挖候选实体特征）；只有多次尝试后仍出现实质冲突时，再建临时简报副本验证。
5. **事务式临时简报副本（Copy-on-Write，不轻易改主简报）**：
   - 只有在**多次尝试后（≥2 次子代理执行）或出现明确冲突（`premise_conflict` / 连续失败）**时，才调用 `propose_brief_draft` 创建一个临时副本（可对多个可疑前提分别建多个副本）。
   - 派子代理带 `draft_id` 按临时副本查证；拿到真实引用 `[C#]` 实证后调用 `commit_brief_draft` 写回主简报（逐步推进），未证出则调用 `discard_brief_draft` 丢弃。
6. **证据链完备性门禁（硬约束）**：
   - 注意 `source_errors`：若是搜索源报错导致 0 条，换词重试，不当作“不存在”。
   - 调用 `submit_answer` 时**必须提供 `constraint_checklist`**，逐条标明每个硬约束的 `status="verified"` 及真实存在的 `citation_id`。
   - 任何约束未拿到直接原文实证（或引用 ID 无效）都会被代码硬拦截退回，严禁把不匹配的实体硬凑在一起！

{stagnation_hint}

{skill_index}

=== 主研究简报（v{brief_version}）===
{brief_json}

=== 临时简报副本（brief_drafts）===
{drafts_json}

=== 阶段摘要（summary_text）===
{summary_text}

=== 已知实证别名 ===
{aliases_json}

=== 已登记引用索引 ===
{citation_index}"""

FINALIZE_PROMPT = """当前搜索已收口（可能因预算熔断）。请严格基于已有真实证据给出总结，**严禁猜测编造或强行把不匹配的实体/约束凑成因果关系**！

问题：{question}
答案格式：{answer_format}
原题硬约束清单：{constraints_json}
阶段摘要：{summary_text}
子代理结果汇总：{subagent_summary}
可用引用清单：
{citations_text}

规则：
1) 逐条填写 `constraint_checklist`：只有能在上方引用清单中找到直接原文支撑的硬约束才能标 `"verified"` 并填入真实 `citation_id`；缺少直接证据的一律老实标 `"unverified"`，严禁硬凑！
2) `final_answer` 给出当前最符合已证实约束的极简短答案（若证据严重不足可留空）。
3) `rationale` 明确分开说明“已证实的部分”与“尚未闭环的缺口”。
严格只输出 JSON：
{{
  "final_answer": "...",
  "rationale": "...",
  "citation_ids": ["C1"],
  "constraint_checklist": [
    {{"constraint": "硬约束1", "status": "verified", "evidence": "依据", "citation_id": "C1"}},
    {{"constraint": "硬约束2", "status": "unverified", "evidence": "缺少直接原文证据", "citation_id": ""}}
  ]
}}"""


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


def validate_evidence_chain(
    *,
    constraint_checklist: list[dict[str, Any]],
    citation_ids: list[str],
    citations: CitationRegistry,
    min_constraints: int = 1,
) -> tuple[bool, list[str], list[dict[str, Any]]]:
    """代码级证据链完备性门禁：不信口头声明，逐条校验状态与真实引用 ID。"""
    normalized: list[dict[str, Any]] = []
    issues: list[str] = []
    valid_ids = {r.id.upper() for r in citations.all_records() if r.url.startswith(("http://", "https://")) and r.quote}

    for raw in constraint_checklist or []:
        if not isinstance(raw, dict):
            continue
        item = ConstraintCheck(
            constraint=str(raw.get("constraint") or "").strip(),
            status="verified" if str(raw.get("status") or "").lower() == "verified" else "unverified",
            evidence=str(raw.get("evidence") or "").strip()[:240],
            citation_id=str(raw.get("citation_id") or "").strip().upper(),
        )
        if item.status == "verified":
            if not item.citation_id or item.citation_id not in valid_ids:
                item.status = "unverified"
                issues.append(f"约束「{item.constraint[:30]}」缺少有效引用ID（提供的 `{item.citation_id}` 不存在）")
        else:
            issues.append(f"约束「{item.constraint[:30]}」尚未证实（unverified）")
        normalized.append(item.model_dump())

    if len(normalized) < max(1, min_constraints):
        issues.append(f"constraint_checklist 条数不足（当前 {len(normalized)}，至少需覆盖 {min_constraints} 条硬约束）")

    if not citations.has_valid_citations(citation_ids):
        issues.append("顶层 citation_ids 中缺少已登记的有效引用")

    return (len(issues) == 0), issues, normalized


def can_propose_brief_draft(subagent_results: list[dict[str, Any]]) -> tuple[bool, str]:
    """临时简报副本触发门槛：必须是多次尝试（≥2次）或已出现冲突/失败，禁止无依据随时改简报。"""
    if len(subagent_results) >= 2:
        return True, f"attempts={len(subagent_results)}"
    for r in subagent_results:
        if r.get("verdict") in ("premise_conflict", "rejected") or r.get("status") in ("timed_out", "no_evidence", "error"):
            return True, f"conflict={r.get('verdict') or r.get('status')}"
    return False, "当前尚未经历多次尝试（<2 次子代理执行）且无冲突反馈，暂不允许创建临时简报副本。"


@tool("task")
def task_schema_tool(
    agent_type: Literal["explorer", "verifier"],
    instruction: str,
    context_mode: Literal["isolated", "snapshot"] = "isolated",
    focus_entity: str = "",
    draft_id: str = "",
) -> str:
    """派生隔离上下文的子代理执行宽搜（explorer）或反向核验（verifier）。若正在验证临时简报副本，请传入 draft_id。"""
    return ""


@tool("propose_brief_draft")
def propose_brief_draft_schema_tool(
    target_assumption: str,
    new_hypothesis: str,
    reason: str,
) -> str:
    """在多次尝试或出现前提冲突后，创建一个临时简报副本（不修改主简报），供后续派子代理验证。"""
    return ""


@tool("commit_brief_draft")
def commit_brief_draft_schema_tool(
    draft_id: str,
    citation_ids: list[str],
    resolution_summary: str,
) -> str:
    """当临时简报副本已拿到有效引用实证时，将其修订写回主简报（主简报版本+1），推进后续研究。"""
    return ""


@tool("discard_brief_draft")
def discard_brief_draft_schema_tool(draft_id: str, reason: str) -> str:
    """丢弃未获实证或被证伪的临时简报副本（主简报保持不受影响）。"""
    return ""


@tool("load_skill")
def load_skill_schema_tool(name: str) -> str:
    """按需加载 SKILL.md 详细策略（可选：deep_search / verify_entity）。"""
    return ""


@tool("submit_answer")
def submit_answer_schema_tool(
    final_answer: str,
    rationale: str,
    citation_ids: list[str],
    constraint_checklist: list[dict[str, Any]],
) -> str:
    """全部硬约束均已拿到真实引用实证闭合后，提交最终极简短答案与逐条约束核对表（缺链将被代码退回）。"""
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
        "brief_drafts": state.get("brief_drafts") or [],
        "messages": messages_to_dict(state.get("messages") or []),
        "summary_text": state.get("summary_text", ""),
        "known_aliases": state.get("known_aliases") or {},
        "subagent_results": state.get("subagent_results") or [],
        "final_answer": state.get("final_answer", ""),
        "rationale": state.get("rationale", ""),
        "citation_ids": state.get("citation_ids") or [],
        "constraint_checklist": state.get("constraint_checklist") or [],
        "chain_complete": bool(state.get("chain_complete", False)),
        "done": bool(state.get("done", False)),
        "budget_reason": state.get("budget_reason", ""),
        "lead_round": int(state.get("lead_round", 0)),
        "stagnant_rounds": int(state.get("stagnant_rounds", 0)),
        "last_progress_sig": str(state.get("last_progress_sig", "")),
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
    metrics: dict[str, int] = {
        "dangling_repairs": 0,
        "source_error_events": 0,
        "subagent_runs": 0,
        "committed_revisions": 0,
    }
    lead_tools_schema = [
        task_schema_tool,
        propose_brief_draft_schema_tool,
        commit_brief_draft_schema_tool,
        discard_brief_draft_schema_tool,
        load_skill_schema_tool,
        submit_answer_schema_tool,
    ]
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
        emitter.emit("node_start", span_id="brief_plan", agent="lead", title="生成初始研究简报（v1 可质疑假设）", status="running")
        resp = await lead_llm.ainvoke([HumanMessage(content=BRIEF_PROMPT.format(question=question))])
        _add_tokens(extract_token_usage(resp))
        raw = str(getattr(resp, "content", "") or "")
        parsed = _parse_json_dict(raw) or {}
        brief = ResearchBrief(
            version=1,
            core_question=str(parsed.get("core_question") or question),
            answer_format=str(parsed.get("answer_format") or "短客观答案"),
            hard_constraints=[str(x) for x in (parsed.get("hard_constraints") or [])],
            initial_clues=[str(x) for x in (parsed.get("initial_clues") or [])],
            plan_steps=[str(x) for x in (parsed.get("plan_steps") or [])],
            done_criteria=[str(x) for x in (parsed.get("done_criteria") or [])],
            revision_history=[],
        )
        msgs: list[BaseMessage] = [HumanMessage(content=f"请研究并给出以下问题的唯一短客观答案（所有硬约束须有实证闭环）：\n{question}")]
        out: dict[str, Any] = {
            "brief": brief.model_dump(),
            "brief_drafts": [],
            "messages": msgs,
            "summary_text": "",
            "known_aliases": {},
            "subagent_results": [],
            "constraint_checklist": [],
            "chain_complete": False,
            "lead_round": 0,
            "stagnant_rounds": 0,
            "last_progress_sig": "",
            "done": False,
        }
        emitter.emit(
            "node_end",
            span_id="brief_plan",
            agent="lead",
            title="初始研究简报完成 (v1)",
            status="ok",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data=brief.model_dump(),
        )
        _checkpoint("01_after_brief", {**state, **out}, next_node="lead_agent")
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
        messages, repaired = repair_dangling_tool_calls(
            messages, emitter=emitter, agent="lead", parent_id=span_id
        )
        metrics["dangling_repairs"] += repaired

        stagnant = int(state.get("stagnant_rounds", 0))
        stagnation_hint = ""
        if stagnant >= cfg.guardrails.stagnation_rounds_trigger:
            stagnation_hint = (
                f"=== 策略切换提示（已连续 {stagnant} 轮无实质新突破）===\n"
                "请**优先换一种解题思路**再继续，而不是重复上一轮查询或强行质疑简报：\n"
                "1) 若此前一直从上游顺推，改从下游已证实属性独立反搜（双向对撞）；\n"
                "2) 若已有候选列表，停止盲搜宽列表，挑特征最强的候选派 `explorer`/`verifier` 深挖具体属性；\n"
                "3) 放宽过窄的关键词、切换中英文/别称；若确有实质冲突，再酌情建临时简报副本验证。"
            )
            emitter.emit(
                "middleware_block",
                parent_id=span_id,
                agent="lead",
                title=f"检测到连续 {stagnant} 轮空转停滞 → 提示换思路",
                status="warn",
                data={"reason": "stagnation_switch_approach", "stagnant_rounds": stagnant},
            )

        brief_dict = state.get("brief") or {}
        brief_ver = int(brief_dict.get("version") or 1)
        cit_lines = [f"- [{c.id}] {'✓' if c.verified else '·'} {c.title or c.url[:48]}" for c in citations.all_records()[-28:]]
        sys_msg = SystemMessage(
            content=LEAD_SYSTEM.format(
                max_conc=cfg.guardrails.max_subagent_concurrency,
                stagnation_hint=stagnation_hint,
                skill_index=skills.render_index_prompt(),
                brief_version=brief_ver,
                brief_json=json.dumps(brief_dict, ensure_ascii=False, indent=2),
                drafts_json=json.dumps(state.get("brief_drafts") or [], ensure_ascii=False, indent=2),
                summary_text=summary_text or "（暂无）",
                aliases_json=json.dumps(state.get("known_aliases") or {}, ensure_ascii=False),
                citation_index="\n".join(cit_lines) or "（暂无引用）",
            )
        )
        resp = await lead_with_tools.ainvoke([sys_msg] + messages)
        _add_tokens(extract_token_usage(resp))
        messages.append(resp)

        tcs = getattr(resp, "tool_calls", None) or []
        tc_names = [str(tc.get("name") or "") for tc in tcs]
        emitter.emit(
            "lead_turn",
            span_id=span_id,
            parent_id="lead",
            agent="lead",
            title=f"Lead 第 {round_no} 轮" + (f" · {', '.join(tc_names)}" if tc_names else " · 结束循环"),
            status="ok",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data={
                "round": round_no,
                "brief_version": brief_ver,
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
        constraint_checklist = list(state.get("constraint_checklist") or [])
        chain_complete = bool(state.get("chain_complete", False))
        known_aliases = {k: list(v) for k, v in (state.get("known_aliases") or {}).items()}
        sub_results = list(state.get("subagent_results") or [])
        brief_dict = dict(state.get("brief") or {})
        brief_drafts = [dict(d) for d in (state.get("brief_drafts") or [])]

        # 处理非 task 工具（事务式简报副本 / 技能 / 证据链门禁交卷）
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

            elif name == "propose_brief_draft":
                allowed, gate_reason = can_propose_brief_draft(sub_results)
                if not allowed:
                    emitter.emit(
                        "middleware_block",
                        parent_id=span_id,
                        agent="lead",
                        title="临时简报副本被门禁拦截（尚未充分尝试或无冲突）",
                        status="warn",
                        data={"reason": gate_reason},
                    )
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps({"accepted": False, "reason": gate_reason}, ensure_ascii=False),
                        )
                    )
                else:
                    draft_id = f"D{len(brief_drafts) + 1}"
                    draft_obj = BriefDraft(
                        draft_id=draft_id,
                        target_assumption=str(args.get("target_assumption") or "").strip(),
                        new_hypothesis=str(args.get("new_hypothesis") or "").strip(),
                        reason=str(args.get("reason") or "").strip(),
                        status="testing",
                    )
                    brief_drafts.append(draft_obj.model_dump())
                    emitter.emit(
                        "brief_draft_proposed",
                        span_id=f"{span_id}_{draft_id}",
                        parent_id=span_id,
                        agent="lead",
                        title=f"创建临时简报副本 {draft_id}: {draft_obj.new_hypothesis[:36]}",
                        status="warn",
                        data=draft_obj.model_dump(),
                    )
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps(
                                {
                                    "accepted": True,
                                    "draft_id": draft_id,
                                    "note": f"主简报(v{brief_dict.get('version', 1)})保持未变。请调用 task(..., draft_id='{draft_id}') 实证验证后决定写回或丢弃。",
                                },
                                ensure_ascii=False,
                            ),
                        )
                    )

            elif name == "commit_brief_draft":
                did = str(args.get("draft_id") or "").strip()
                ev_cids = [str(x).strip() for x in (args.get("citation_ids") or []) if str(x).strip()]
                res_sum = str(args.get("resolution_summary") or "").strip()
                target = next((d for d in brief_drafts if d.get("draft_id") == did and d.get("status") == "testing"), None)
                if target is None:
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps({"committed": False, "reason": f"未找到处于 testing 状态的副本 {did}"}, ensure_ascii=False),
                        )
                    )
                elif not citations.has_valid_citations(ev_cids):
                    emitter.emit(
                        "middleware_block",
                        parent_id=span_id,
                        agent="lead",
                        title=f"拒绝写回副本 {did}：缺少有效引用实证",
                        status="warn",
                        data={"draft_id": did, "citation_ids": ev_cids},
                    )
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps(
                                {"committed": False, "reason": "写回主简报必须附带至少 1 个已登记的有效引用 ID（[C#]）。"},
                                ensure_ascii=False,
                            ),
                        )
                    )
                else:
                    target["status"] = "committed"
                    target["evidence_cids"] = ev_cids
                    target["resolution"] = res_sum
                    old_ver = int(brief_dict.get("version") or 1)
                    brief_dict["version"] = old_ver + 1
                    hist = list(brief_dict.get("revision_history") or [])
                    hist.append(
                        {
                            "version": brief_dict["version"],
                            "draft_id": did,
                            "replaced": target.get("target_assumption"),
                            "adopted": target.get("new_hypothesis"),
                            "resolution": res_sum,
                            "citation_ids": ev_cids,
                        }
                    )
                    brief_dict["revision_history"] = hist
                    steps = list(brief_dict.get("plan_steps") or [])
                    steps.append(f"[v{brief_dict['version']} 实证修订({did})] {target.get('new_hypothesis')}")
                    brief_dict["plan_steps"] = steps
                    metrics["committed_revisions"] += 1
                    emitter.emit(
                        "brief_committed",
                        span_id=f"{span_id}_commit_{did}",
                        parent_id=span_id,
                        agent="lead",
                        title=f"临时副本 {did} 验证通过 → 写回主简报 v{brief_dict['version']}",
                        status="ok",
                        data={"draft": target, "brief_version": brief_dict["version"]},
                    )
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps({"committed": True, "brief_version": brief_dict["version"]}, ensure_ascii=False),
                        )
                    )

            elif name == "discard_brief_draft":
                did = str(args.get("draft_id") or "").strip()
                reason = str(args.get("reason") or "").strip()
                target = next((d for d in brief_drafts if d.get("draft_id") == did and d.get("status") == "testing"), None)
                if target is not None:
                    target["status"] = "discarded"
                    target["resolution"] = reason
                    emitter.emit(
                        "brief_discarded",
                        span_id=f"{span_id}_discard_{did}",
                        parent_id=span_id,
                        agent="lead",
                        title=f"丢弃临时副本 {did}（主简报未变）",
                        status="muted",
                        data={"draft_id": did, "reason": reason},
                    )
                    new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=json.dumps({"discarded": True, "draft_id": did}, ensure_ascii=False)))
                else:
                    new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=json.dumps({"discarded": False, "reason": f"未找到副本 {did}"}, ensure_ascii=False)))

            elif name == "submit_answer":
                cand_answer = str(args.get("final_answer") or "").strip()
                cand_rat = str(args.get("rationale") or "").strip()
                cand_cids = [str(c).strip() for c in (args.get("citation_ids") or []) if str(c).strip()]
                cand_checks = args.get("constraint_checklist") or []
                min_c = min(len(brief_dict.get("hard_constraints") or []), 2) or 1
                is_complete, issues, norm_checks = validate_evidence_chain(
                    constraint_checklist=cand_checks,
                    citation_ids=cand_cids,
                    citations=citations,
                    min_constraints=min_c,
                )
                has_budget, _ = budget.check()
                if not is_complete and has_budget:
                    emitter.emit(
                        "middleware_block",
                        span_id=f"{span_id}_gate_reject",
                        parent_id=span_id,
                        agent="lead",
                        title=f"证据链门禁拦截交卷：{len(issues)} 处未闭合",
                        status="warn",
                        data={"candidate_answer": cand_answer, "issues": issues, "checklist": norm_checks},
                    )
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps(
                                {
                                    "accepted": False,
                                    "reason": "证据链尚不完整，代码门禁拒绝提前交卷！请针对下列缺口派 verifier 反向核验，或创建临时简报副本质疑上游前提。",
                                    "issues": issues,
                                },
                                ensure_ascii=False,
                            ),
                        )
                    )
                else:
                    final_answer = cand_answer
                    rationale = cand_rat
                    citation_ids = cand_cids
                    constraint_checklist = norm_checks
                    chain_complete = is_complete
                    done_flag = True
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name=name,
                            content=json.dumps(
                                {"accepted": True, "final_answer": final_answer, "chain_complete": chain_complete},
                                ensure_ascii=False,
                            ),
                        )
                    )
            else:
                new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=f"未知工具: {name}"))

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

        brief_obj = ResearchBrief.model_validate(brief_dict or {})
        draft_map = {d["draft_id"]: BriefDraft.model_validate(d) for d in brief_drafts if d.get("draft_id")}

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
                did = str(args.get("draft_id") or "").strip()
                draft_obj = draft_map.get(did) if did else None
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
                    draft=draft_obj,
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
        # 计算本轮是否有实质进展（仅看已核验引用数、新候选集合变化或主简报版本提升）
        verified_cids = sum(1 for c in citations.all_records() if c.verified)
        unique_cands = sorted({c for r in sub_results for c in (r.get("candidates") or []) if c})
        progress_sig = f"v{brief_dict.get('version', 1)}|ver{verified_cids}|cand{len(unique_cands)}"
        prev_sig = str(state.get("last_progress_sig") or "")
        if not prev_sig or progress_sig != prev_sig:
            new_stagnant = 0
        else:
            new_stagnant = int(state.get("stagnant_rounds", 0)) + 1

        out: dict[str, Any] = {
            "brief": brief_dict,
            "brief_drafts": brief_drafts,
            "messages": messages,
            "known_aliases": known_aliases,
            "subagent_results": sub_results,
            "done": done_flag,
            "final_answer": final_answer,
            "rationale": rationale,
            "citation_ids": citation_ids,
            "constraint_checklist": constraint_checklist,
            "chain_complete": chain_complete,
            "stagnant_rounds": new_stagnant,
            "last_progress_sig": progress_sig,
        }
        _checkpoint(
            f"{round_no + 1:02d}_after_lead_r{round_no}",
            {**state, **out},
            next_node="finalize_answer" if done_flag else "lead_agent",
        )
        return out

    async def finalize_answer_node(state: FlowState) -> dict[str, Any]:
        _check_cancel()
        if state.get("final_answer") and state.get("chain_complete"):
            return {
                "final_answer": state["final_answer"],
                "rationale": state.get("rationale", ""),
                "citation_ids": state.get("citation_ids") or [],
                "constraint_checklist": state.get("constraint_checklist") or [],
                "chain_complete": True,
            }
        t0 = time.perf_counter()
        emitter.emit("node_start", span_id="finalize", agent="lead", title="证据链终审与诚实收口", status="running")
        brief_obj = ResearchBrief.model_validate(state.get("brief") or {})
        sub_digest = [
            {
                "task_id": r.get("task_id"),
                "agent_type": r.get("agent_type"),
                "draft_id": r.get("draft_id"),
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
            constraints_json=json.dumps(brief_obj.hard_constraints, ensure_ascii=False),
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
        checks_raw = obj.get("constraint_checklist") or []
        min_c = min(len(brief_obj.hard_constraints), 2) or 1
        is_complete, issues, norm_checks = validate_evidence_chain(
            constraint_checklist=checks_raw,
            citation_ids=cids,
            citations=citations,
            min_constraints=min_c,
        )
        emitter.emit(
            "node_end",
            span_id="finalize",
            agent="lead",
            title=f"最终结论: {ans[:32] or '（空）'} · {'证据链完整 ✓' if is_complete else '存在断链 ⚠'}",
            status="ok" if is_complete else "warn",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data={
                "final_answer": ans,
                "rationale": rat,
                "citation_ids": cids,
                "chain_complete": is_complete,
                "gate_issues": issues,
                "constraint_checklist": norm_checks,
            },
        )
        return {
            "final_answer": ans,
            "rationale": rat,
            "citation_ids": cids,
            "constraint_checklist": norm_checks,
            "chain_complete": is_complete,
        }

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
        brief_drafts=cp.get("brief_drafts") or [],
        messages=messages_from_dict(cp.get("messages") or []),
        summary_text=cp.get("summary_text", ""),
        known_aliases=cp.get("known_aliases") or {},
        subagent_results=cp.get("subagent_results") or [],
        final_answer=cp.get("final_answer", ""),
        rationale=cp.get("rationale", ""),
        citation_ids=cp.get("citation_ids") or [],
        constraint_checklist=cp.get("constraint_checklist") or [],
        chain_complete=bool(cp.get("chain_complete", False)),
        done=bool(cp.get("done", False)),
        budget_reason=cp.get("budget_reason", ""),
        lead_round=int(cp.get("lead_round", 0)),
        stagnant_rounds=int(cp.get("stagnant_rounds", 0)),
        last_progress_sig=str(cp.get("last_progress_sig", "")),
    )
