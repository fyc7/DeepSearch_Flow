# -*- coding: utf-8 -*-
"""DeepSearch_Flow 核心 LangGraph 主图（v0.4.0）：
- 硬约束（hard_constraints）与待验猜测（hypotheses）彻底分离（方案 B）：
  * hard_constraints 只忠实摘自原题字面表述，始终只读，严禁篡改或窄化
  * hypotheses 允许模型先给少量猜测加速破局，但默认全部标为 pending；核验前严禁作为下游前提
- 去掉“质疑/临时简报副本”机制，改为轻量 `verify_hypothesis` 核验工具：
  * 核验调用**不计入 subagent_runs，也不占 SubagentLimit 并发配额**，可与 task() 并行执行
  * 核验结果：verified（升格事实，附 [C#]）/ discarded（作废换方向）/ pending（缺证或源报错）
- 保留：解耦未证实前提（双向独立枚举再对撞）与代码级「证据链完备性门禁」
"""
from __future__ import annotations

from . import observations as obs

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

from .config import ContentFilterError, FlowConfig, extract_token_usage, is_content_filtered
from .events import TraceEmitter
from .ledger import _claim_key, _clamp_rubric, apply_ledger_ops, dependencies, next_id, register_hypothesis, rubric_score, valid_refs
from .mentor import SHARED_RUBRIC_RULES, dedupe_issues, previous_watch, review_round, update_issues
from .middlewares import (
    BudgetGuard,
    enforce_subagent_limit,
    maybe_summarize_messages,
    repair_dangling_tool_calls,
)
from .schemas import ConstraintCheck, Document, HypothesisItem, ResearchBrief, SubagentResult, TokenTotals
from .skills import SkillRegistry
from .subagents import run_subagent, verify_hypothesis_item
from .tools.citations import CitationRegistry, citation_quality_tag
from .workspace import RunWorkspace


class FlowState(TypedDict, total=False):
    question: str
    brief: dict[str, Any]
    hypotheses: list[dict[str, Any]]
    rejected_clues: list[dict[str, Any]]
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
    revision_log: list[dict[str, Any]]
    mentor_reviews: list[dict[str, Any]]
    mentor_guidance: str
    mentor_drift_streak: int
    mentor_last_status: str


BRIEF_PROMPT = """请把原题拆成只读硬约束、实体槽位与最多 2 条待验猜测（勿把猜测混入硬约束）。
1. `hard_constraints`：忠实保留原题字面与原语言关键名词（不窄化、不把多个不同实体合并译成一个词）。
2. `entities` / `target_ref`：用 `E1/E2...` 保留多个原词实体，`target_ref` 写清最终疑问词回指哪个槽位的哪项属性。
3. `hypotheses`：≤2 条正交原子猜测（默认 `pending`）。
""" + SHARED_RUBRIC_RULES + """

问题：{question}
只输出合法 JSON：
{{
  "core_question": "最终要找什么",
  "answer_format": "短客观答案格式",
  "target_ref": "最终提问回指的槽位与属性",
  "entities": [{{"slot": "E1", "orig": "原词", "role": "作用"}}],
  "hard_constraints": ["保留原词的硬约束"],
  "hypotheses": [{{"id": "H1", "claim": "原子方向", "mapped_constraint": "对应约束", "suggested_query": "查询词", "confidence": 4, "scope_reduction": 4, "verifiability": 5, "score_reason": "依据"}}],
  "plan_steps": ["2 条核验 + 1 条避让盲区探索"],
  "done_criteria": ["硬约束均获原文引用闭环"]
}}"""

LEAD_SYSTEM = """你是研究总控 `Lead`，目标是凭可核验原文证据链给出唯一短客观答案。
1. **前提纪律**：仅 `verified` 且 `needs_relevance_check=false` 的项可作前提（`depends_on` 只填直接依赖）；冲突以最新账本为准。
2. **2+1 节拍**：每轮优先核验 ≤2 条高分/待重试正交猜测（`verify_hypothesis`，不占子代理配额）；探索期派 1 个 `explorer`（限探路），强候选收敛期优先 `verifier` 点杀未闭环硬约束；`add_hypothesis` 一次仅加 1 个原子事实（按 1~5 三维打分）。
3. **子代理（`task`，并发 ≤{max_conc}）**：`explorer` 宽搜与收集别名；`verifier` 独立核验强候选；默认 `context_mode="isolated"`，复杂时用 `"snapshot"`。
4. **收口**：源报错/0 条须换词重试，勿重搜 `rejected_clues`；`submit_answer` 须 1:1 覆盖全部 `hard_constraints` 并附真实 `citation_id`。

{skill_index}

[硬约束] {constraints_json}{static_question_block}"""

LEAD_DYNAMIC_TEMPLATE = """[本轮实时状态快照 · 仅临时注入末尾不入历史，决策以此处最新账本为准]
[猜测账本] {hypotheses_json}
[已证伪] {rejected_json}
[摘要] {summary_text}
[实证别名] {aliases_json}
[引用索引] {citation_index}{mentor_block}"""

MENTOR_ALIGN_PROMPT = """你是独立终审老师，仅依据本次提交的引用原文审查答案是否忠实回答原题。

原题：{question}
格式：{answer_format}
硬约束：{constraints_json}
实体槽位：{entities_hint}
待核缺口：{open_issues}
待审答案：{final_answer}
待审推理：{rationale}
核对表：{checklist_json}
引用原文：{citations_text}

审查规则（任一未过则列入 `issues` 并置 `aligned=false`）：
1. **指代与对齐**：先在 `target_entity` 写出最终疑问词回指的具体实体（多个相近实体须逐一区分），答案必须严格对应它；若不唯一，`final_answer` 仅放最可能极简主答案，不唯一说明放 `rationale`。
2. **实证与算式**：`verified` 项须由引用原文直接推出（不偷换主语、不缺半句）；含数值或年份间隔约束时须显式写出 `A + Δ = B` 验算，不成立即驳回。
3. **否定/穷尽条件**：明确排他条件须核查主要权威来源并排除高相关替代候选；当候选已获一手正面支撑、且已完成定向反查仍无反证时，允许放行并在 `rationale` 注明已检索边界，**不得仅因未抓齐 100% 全量全文逐字计词为 0 或剩余旁支未逐一枚举而驳回**。
4. **主干桥接 vs 旁支约束**：通向 `target_entity` 的必经主干缺失必须驳回；不影响唯一性的旁支缺失可标 `unverified` 并说明未闭环，允许放行。
5. **缺口关闭**：仅当本次引用直接解答旧缺口时填入 `resolved_issues`（附 `issue / citation_ids / reason`），否则保留在 `issues`。

只输出合法 JSON：
{{"target_entity": "回指实体", "aligned": true, "reason": "≤120字结论", "issues": [], "resolved_issues": [], "guidance": ""}}"""

FINALIZE_PROMPT = """搜索已收口，请仅基于真实证据总结（严禁编造或强凑因果）。
原题：{question} | 格式：{answer_format}
硬约束：{constraints_json}
猜测状态（仅 verified 且 needs_relevance_check=false 可作前提）：{hypotheses_json}
摘要：{summary_text}
子代理汇总：{subagent_summary}
引用清单：{citations_text}

规则：
1. `constraint_checklist` 须 1:1 原样覆盖全部硬约束；有直接原文支撑才标 `verified` 并填 `citation_id`，否则 `unverified`。
2. `final_answer` 给出极简短答案（若不唯一，仅放最可能主答案，说明放 `rationale`；只要已有至少 1 条相关候选证据，必须给出最可能极简短答案，将未证实缺口与边界写入 `rationale`；仅当完全零候选线索时才留空）。
3. `rationale` 分开写“已证实”与“未闭环缺口”。
只输出合法 JSON：
{{"final_answer": "", "rationale": "", "citation_ids": ["C1"], "constraint_checklist": [{{"constraint": "原硬约束", "status": "verified|unverified", "evidence": "依据", "citation_id": "C1"}}]}}"""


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


def _norm_constraint_key(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def validate_evidence_chain(
    *,
    constraint_checklist: list[dict[str, Any]],
    citation_ids: list[str],
    citations: CitationRegistry,
    min_constraints: int = 1,
    required_constraints: Optional[list[str]] = None,
) -> tuple[bool, list[str], list[dict[str, Any]]]:
    """代码级证据链门禁：校验引用真实性与 hard_constraints 覆盖（兼容编号/H# 映射，避免抄写微差误杀）。"""
    normalized: list[dict[str, Any]] = []
    issues: list[str] = []
    valid_ids = {r.id.upper() for r in citations.all_records() if r.url.startswith(("http://", "https://")) and r.quote}
    req_list = [str(x).strip() for x in (required_constraints or []) if str(x).strip()]
    indexed_labels: list[str] = []

    for raw in constraint_checklist or []:
        raw = raw.model_dump() if hasattr(raw, "model_dump") else raw
        if not isinstance(raw, dict):
            continue
        raw_status = str(raw.get("status") or "").strip().lower()
        norm_status: Literal["verified", "unverified"] = (
            "verified"
            if raw_status in ("verified", "satisfied", "supported", "pass", "passed", "true")
            or (not raw_status and raw.get("satisfied") is True)
            else "unverified"
        )
        cid = str(raw.get("citation_id") or "").strip().upper()
        if (not cid or cid not in valid_ids) and isinstance(raw.get("citation_ids"), list):
            cand_list = [str(x).strip().upper() for x in raw["citation_ids"] if str(x).strip()]
            cid = next((x for x in cand_list if x in valid_ids), "") or (cand_list[0] if cand_list else cid)
        ev_text = str(raw.get("evidence") or raw.get("detail") or raw.get("note") or raw.get("reason") or "").strip()[:240]
        label = str(raw.get("constraint") or "").strip()
        indexed_labels.append(str(raw.get("constraint_id") or "").strip().upper())
        item = ConstraintCheck(constraint=label, status=norm_status, evidence=ev_text, citation_id=cid)
        if item.status == "verified":
            if not item.citation_id or item.citation_id not in valid_ids:
                item.status = "unverified"
                issues.append(f"约束「{item.constraint[:30]}」缺少有效引用ID（提供的 `{item.citation_id}` 不存在）")
        else:
            issues.append(f"约束「{item.constraint[:30]}」尚未证实（unverified）")
        normalized.append(item.model_dump())

    if req_list:
        used_idx: set[int] = set()
        orig_len = len(indexed_labels)
        for pos, rc in enumerate(req_list, start=1):
            rc_key = _norm_constraint_key(rc)
            if not rc_key:
                continue
            aliases = {f"H{pos}", f"C_H{pos}", f"K{pos}", str(pos)}
            hit_idx = next(
                (
                    i for i in range(orig_len)
                    if i not in used_idx and (
                        indexed_labels[i] in aliases
                        or normalized[i]["constraint"].strip().upper() in aliases
                        or _norm_constraint_key(normalized[i]["constraint"]) == rc_key
                    )
                ),
                None,
            )
            if hit_idx is None:
                issues.append(f"遗漏只读硬约束未原样核对：「{rc[:36]}」")
                normalized.append(ConstraintCheck(constraint=rc, status="unverified", evidence="提交清单遗漏该只读硬约束（门禁拦截）", citation_id="").model_dump())
            else:
                used_idx.add(hit_idx)
    elif len(normalized) < max(1, min_constraints):
        issues.append(f"constraint_checklist 条数不足（当前 {len(normalized)}，至少需覆盖 {min_constraints} 条硬约束）")

    if not valid_refs(citations, citation_ids):
        issues.append("顶层 citation_ids 为空或含未登记、无原文的引用")

    return (len(issues) == 0), issues, normalized


def _build_live_checklist(
    hard_constraints: list[str],
    hypotheses: list[dict[str, Any]],
    existing: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """生成运行中实时展示的硬约束核对条（优先使用终审结果，运行中由已核实猜测实时点亮）。"""
    if existing:
        return existing
    out: list[dict[str, Any]] = []
    for hc in hard_constraints:
        matched = next(
            (
                h
                for h in hypotheses
                if h.get("status") == "verified"
                and not h.get("needs_relevance_check")
                and h.get("citation_ids")
                and (
                    (h.get("mapped_constraint") or "").strip() == hc.strip()
                    or (h.get("mapped_constraint") and h.get("mapped_constraint") in hc)
                    or (hc[:10] and hc[:10] in (h.get("mapped_constraint") or ""))
                )
            ),
            None,
        )
        if matched:
            out.append(
                {
                    "constraint": hc,
                    "status": "verified",
                    "evidence": str(matched.get("evidence") or "")[:160],
                    "citation_id": str((matched.get("citation_ids") or [""])[0]),
                }
            )
        else:
            out.append({"constraint": hc, "status": "unverified", "evidence": "核验中 / 待闭环", "citation_id": ""})
    return out


def _build_referenced_citations_text(
    citations: CitationRegistry,
    norm_checks: list[dict[str, Any]],
    hypotheses: Optional[list[dict[str, Any]]] = None,
    extra_cids: Optional[list[str]] = None,
) -> str:
    """精确回取全部被核对表/猜测/顶层答案引用的 [C#] 原文（绝不因 [-32:] 截断让老师盲审）。"""
    all_recs = citations.all_records()
    by_id = {r.id.upper(): r for r in all_recs}
    wanted: list[str] = []
    for c in (extra_cids or []):
        cu = str(c).strip().upper()
        if cu and cu in by_id and cu not in wanted:
            wanted.append(cu)
    for row in (norm_checks or []):
        cu = str(row.get("citation_id") or "").strip().upper()
        if cu and cu in by_id and cu not in wanted:
            wanted.append(cu)
    for h in (hypotheses or []):
        if h.get("status") == "verified":
            for c in (h.get("citation_ids") or []):
                cu = str(c).strip().upper()
                if cu and cu in by_id and cu not in wanted:
                    wanted.append(cu)
    # 再补充最近 10 条引用作为对照背景
    for r in all_recs[-10:]:
        cu = r.id.upper()
        if cu not in wanted:
            wanted.append(cu)
    lines = [
        f"[{by_id[k].id}] {'✓' if by_id[k].verified else '·'}{citation_quality_tag(by_id[k])} {by_id[k].title} | {by_id[k].quote}"
        for k in wanted
    ]
    return "\n".join(lines) or "（无引用）"


def _emit_progress_snapshot(
    *,
    emitter: TraceEmitter,
    brief_dict: dict[str, Any],
    hypotheses: list[dict[str, Any]],
    rejected_clues: list[dict[str, Any]],
    existing_checklist: list[dict[str, Any]],
    budget: BudgetGuard,
    tokens: TokenTotals,
    metrics: dict[str, int],
    revision_log: Optional[list[dict[str, Any]]] = None,
    mentor_reviews: Optional[list[dict[str, Any]]] = None,
) -> None:
    hard_constraints = brief_dict.get("hard_constraints") or []
    checklist = _build_live_checklist(hard_constraints, hypotheses, existing_checklist)
    emitter.emit(
        "progress_snapshot",
        parent_id="lead",
        agent="system",
        title="进度快照",
        status="muted",
        data={
            "constraint_checklist": checklist,
            "hypotheses": hypotheses,
            "rejected_clues": rejected_clues,
            "revision_log": revision_log or [],
            "mentor_reviews": mentor_reviews or [],
            "lead_steps": budget.lead_steps,
            "total_tool_calls": budget.tool_calls,
            "subagent_runs": metrics["subagent_runs"],
            "hypothesis_checks": metrics["hypothesis_checks"],
            "source_error_events": metrics["source_error_events"],
            "tokens": tokens.model_dump(),
            "elapsed_ms": int(budget.elapsed_s * 1000),
        },
    )


@tool("task")
def task_schema_tool(
    agent_type: Literal["explorer", "verifier"],
    instruction: str,
    context_mode: Literal["isolated", "snapshot"] = "isolated",
    focus_entity: str = "",
) -> str:
    """派生隔离上下文的子代理执行宽搜（explorer）或独立核验（verifier）。受单轮并发上限控制。"""
    return ""


@tool("verify_hypothesis")
def verify_hypothesis_schema_tool(hypothesis_id: str, query: str = "") -> str:
    """轻量核验某条待验猜测（H1/H2...），不计入 subagent 并发数量限制。可传自定义 query 覆盖建议查询。"""
    return ""


@tool("add_hypothesis")
def add_hypothesis_schema_tool(
    claim: str,
    mapped_constraint: str = "",
    suggested_query: str = "",
    confidence: int = 3,
    scope_reduction: int = 3,
    verifiability: int = 3,
    score_reason: str = "",
    depends_on: Optional[list[str]] = None,
) -> str:
    """登记单一待验猜测，3 维打分各 1~5。depends_on 仅填确实依赖的已核实前提 ID。"""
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
    constraint_checklist: list[ConstraintCheck],
) -> str:
    """全部硬约束均已获真实引用实证闭合后，提交极简短答案与逐条约束核对表（每项含 constraint/status/evidence/citation_id；若不唯一，说明放 rationale）。"""
    return ""


def serialize_checkpoint_state(
    state: FlowState,
    *,
    citations: CitationRegistry,
    budget: BudgetGuard,
    tokens: TokenTotals,
    dangling_repairs: int,
    source_error_events: int,
    hypothesis_checks: int,
    next_node: str,
) -> dict[str, Any]:
    return {
        "next_node": next_node,
        "question": state.get("question", ""),
        "brief": state.get("brief") or {},
        "hypotheses": state.get("hypotheses") or [],
        "rejected_clues": state.get("rejected_clues") or [],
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
        "citations": citations.dump(),
        "budget": budget.snapshot(),
        "tokens": tokens.model_dump(),
        "dangling_repairs": dangling_repairs,
        "source_error_events": source_error_events,
        "hypothesis_checks": hypothesis_checks,
        "revision_log": state.get("revision_log") or [],
        "mentor_reviews": state.get("mentor_reviews") or [],
        "mentor_guidance": state.get("mentor_guidance", ""),
        "mentor_drift_streak": int(state.get("mentor_drift_streak", 0)),
        "mentor_last_status": state.get("mentor_last_status", ""),
    }


async def generate_brief(*, question: str, lead_llm, emitter, token_sink) -> tuple[ResearchBrief, bool]:
    t0 = time.perf_counter()
    resp = await lead_llm.ainvoke([HumanMessage(content=BRIEF_PROMPT.format(question=question))])
    token_sink(extract_token_usage(resp))
    if is_content_filtered(resp):
        emitter.emit(
            "node_end",
            span_id="brief_plan",
            agent="lead",
            title="拆解硬约束触发模型服务端 content_filter（输出被清空）",
            status="error",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data={"phase": "brief_plan", "finish_reason": "content_filter"},
        )
        raise ContentFilterError("模型服务端触发 content_filter（输出被清空，phase=brief_plan）")
    raw = str(getattr(resp, "content", "") or "")
    obs.record("brief_attempt", attempt=1, text=raw)
    parsed = _parse_json_dict(raw) or {}
    hard_constraints = [str(x).strip() for x in (parsed.get("hard_constraints") or []) if str(x).strip()]
    brief_fallback = False
    if not hard_constraints:
        # v0.8.2: 简报 JSON 解析失败时自动重试 1 次，仍失败以原题保底，严禁 0 条铁律静默空跑
        retry_prompt = (
            BRIEF_PROMPT.format(question=question)
            + "\n\n【格式纠正】：你上一次输出未成功解析出合法 JSON 或 hard_constraints 为空。"
            "请严格只输出一个完整合法的 JSON 对象（不要注释、不要多余文字或代码块），确保 hard_constraints 非空。"
        )
        resp_retry = await lead_llm.ainvoke([HumanMessage(content=retry_prompt)])
        token_sink(extract_token_usage(resp_retry))
        if is_content_filtered(resp_retry):
            emitter.emit(
                "node_end",
                span_id="brief_plan",
                agent="lead",
                title="拆解硬约束重试触发模型服务端 content_filter（输出被清空）",
                status="error",
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                data={"phase": "brief_plan_retry", "finish_reason": "content_filter"},
            )
            raise ContentFilterError("模型服务端触发 content_filter（输出被清空，phase=brief_plan_retry）")
        raw_retry = str(getattr(resp_retry, "content", "") or "")
        obs.record("brief_attempt", attempt=2, reason="empty_constraints_or_invalid_json", text=raw_retry)
        parsed = _parse_json_dict(raw_retry) or {}
        hard_constraints = [str(x).strip() for x in (parsed.get("hard_constraints") or []) if str(x).strip()]
        if not hard_constraints:
            hard_constraints = [question.strip()] if question.strip() else ["忠实回答原题"]
            brief_fallback = True

    hyps: list[HypothesisItem] = []
    for idx, item in enumerate((parsed.get("hypotheses") or [])[:2], start=1):
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim") or "").strip()
        if not claim:
            continue
        hyps.append(
            HypothesisItem(
                id=f"H{idx}",
                claim=claim,
                mapped_constraint=str(item.get("mapped_constraint") or "").strip(),
                suggested_query=str(item.get("suggested_query") or "").strip(),
                confidence=_clamp_rubric(item.get("confidence"), 3),
                scope_reduction=_clamp_rubric(item.get("scope_reduction"), 3),
                verifiability=_clamp_rubric(item.get("verifiability"), 3),
                score_reason=str(item.get("score_reason") or "").strip()[:140],
                status="pending",
            )
        )

    raw_entities = parsed.get("entities") or []
    norm_entities: list[dict[str, str]] = []
    if isinstance(raw_entities, list):
        for ent in raw_entities[:10]:
            if isinstance(ent, dict) and str(ent.get("orig") or "").strip():
                norm_entities.append(
                    {
                        "slot": str(ent.get("slot") or f"E{len(norm_entities) + 1}").strip()[:16],
                        "orig": str(ent.get("orig") or "").strip()[:120],
                        "role": str(ent.get("role") or "").strip()[:120],
                    }
                )
    brief = ResearchBrief(
        core_question=str(parsed.get("core_question") or question),
        answer_format=str(parsed.get("answer_format") or "短客观答案"),
        target_ref=str(parsed.get("target_ref") or "").strip()[:240],
        entities=norm_entities,
        hard_constraints=hard_constraints,
        hypotheses=hyps,
        plan_steps=[str(x).strip() for x in (parsed.get("plan_steps") or []) if str(x).strip()],
        done_criteria=[str(x).strip() for x in (parsed.get("done_criteria") or []) if str(x).strip()],
    )
    return brief, brief_fallback


def build_flow_runtime(
    *,
    cfg: FlowConfig,
    lead_llm: Any,
    flash_llm: Any,
    mentor_llm: Optional[Any] = None,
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
    initial_hypothesis_checks: int = 0,
):
    """组装 LangGraph 主图，并返回 (compiled_graph, metrics_dict)。"""
    metrics: dict[str, int] = {
        "dangling_repairs": 0,
        "source_error_events": 0,
        "subagent_runs": 0,
        "hypothesis_checks": initial_hypothesis_checks,
    }
    lead_system = LEAD_SYSTEM
    lead_tools_schema = [
        task_schema_tool,
        verify_hypothesis_schema_tool,
        add_hypothesis_schema_tool,
        load_skill_schema_tool,
        submit_answer_schema_tool,
    ]
    lead_with_tools = lead_llm.bind_tools(lead_tools_schema)
    mentor_model = mentor_llm if mentor_llm is not None else lead_llm
    dead_urls: set[tuple[str, str]] = set()
    url_cache: dict[str, Document] = {}
    compress_cache: dict[tuple[str, str, str], Any] = {}
    seen_queries: set[str] = set()

    def _add_tokens(usage: dict[str, int]) -> None:
        tokens.add(usage)

    async def _run_mentor_align(
        *,
        question: str,
        brief_dict: dict[str, Any],
        final_answer: str,
        rationale: str,
        norm_checks: list[dict[str, Any]],
        round_no: int,
        hypotheses: Optional[list[dict[str, Any]]] = None,
        extra_cids: Optional[list[str]] = None,
        open_issues: Optional[list[str]] = None,
    ) -> tuple[bool, list[str], str, str, list[dict]]:
        tm = time.perf_counter()
        cit_text = _build_referenced_citations_text(citations, norm_checks, hypotheses=hypotheses, extra_cids=extra_cids)
        entities_hint = ""
        if brief_dict.get("target_ref") or brief_dict.get("entities"):
            entities_hint = json.dumps(
                {"target_ref": brief_dict.get("target_ref") or "", "entities": brief_dict.get("entities") or []},
                ensure_ascii=False,
            )
        prompt = MENTOR_ALIGN_PROMPT.format(
            open_issues=json.dumps(open_issues or [], ensure_ascii=False),
            question=question,
            answer_format=brief_dict.get("answer_format") or "短客观答案",
            constraints_json=json.dumps(brief_dict.get("hard_constraints") or [], ensure_ascii=False, indent=2),
            entities_hint=entities_hint or "（未单列，请直接对照原题）",
            final_answer=final_answer,
            rationale=rationale,
            checklist_json=json.dumps(norm_checks, ensure_ascii=False, indent=2),
            citations_text=cit_text,
        )
        try:
            obj = await _ask_mentor(prompt)
            if type(obj.get("aligned")) is not bool or not isinstance(obj.get("issues"), list):
                raise ValueError("invalid mentor align output")
            target_entity = str(obj.get("target_entity") or "").strip()[:180]
            m_reason = str(obj.get("reason") or "").strip()[:200]
            m_issues = [str(x).strip() for x in (obj.get("issues") or []) if str(x).strip()][:5]
            m_guidance = str(obj.get("guidance") or "").strip()[:200]
            # 硬铁律：只要老师自己列出了未解决 issues，代码强制驳回，不准“嘴上挑刺手下放行”！
            submitted = {str(c).strip().upper() for c in extra_cids or []}
            submitted.update(str(row.get("citation_id") or "").upper() for row in norm_checks)
            remaining, resolved = update_issues(open_issues or [], obj, citations)
            kept_resolved = [r for r in resolved if r.get("superseded_by") or set(r["citation_ids"]) <= submitted]
            reopened = [r["issue"] for r in resolved if not r.get("superseded_by") and set(r["citation_ids"]) - submitted]
            superseded_carry = [r["superseded_by"] for r in kept_resolved if r.get("superseded_by")]
            resolved = kept_resolved
            closed = {r["issue"] for r in resolved}
            carry = [x for x in (open_issues or []) if x not in closed] + reopened + superseded_carry
            m_issues = dedupe_issues(m_issues + carry, limit=8)
            aligned = obj["aligned"] and not m_issues and bool(final_answer.strip())
        except Exception as exc:
            emitter.emit(
                "mentor_review",
                span_id=f"mentor_align_r{round_no}",
                parent_id="lead",
                agent="mentor",
                title=f"终审未通过（解析/调用异常: {type(exc).__name__}）",
                status="warn",
                elapsed_ms=int((time.perf_counter() - tm) * 1000),
                data={"phase": "final_align", "aligned": False, "round": round_no,
                      "reason": type(exc).__name__, "issues": ["终审未完成"], "guidance": ""},
            )
            return False, ["终审未完成"], "请重新提交证据链供终审。", "终审未完成", []
        emitter.emit(
            "mentor_review",
            span_id=f"mentor_align_r{round_no}",
            parent_id="lead",
            agent="mentor",
            title=f"老师终审 · {'答问对齐通过 ✓' if aligned else '拦截驳回 ✗'}",
            status="ok" if aligned else "warn",
            elapsed_ms=int((time.perf_counter() - tm) * 1000),
            data={
                "phase": "final_align",
                "round": round_no,
                "target_entity": target_entity,
                "aligned": aligned,
                "reason": m_reason,
                "issues": m_issues,
                "resolved_issues": resolved,
                "guidance": m_guidance,
            },
        )
        return aligned, m_issues, m_guidance, m_reason, resolved

    async def _ask_mentor(prompt: str) -> dict:
        _check_cancel()
        resp = await asyncio.wait_for(mentor_model.ainvoke([HumanMessage(content=prompt)]),
                                      timeout=budget.remaining_seconds())
        _add_tokens(extract_token_usage(resp))
        if is_content_filtered(resp):
            raise ContentFilterError("模型服务端触发 content_filter（输出被清空，phase=mentor）")
        return _parse_json_dict(str(getattr(resp, "content", "") or "")) or {}

    def _emit_watch(rec: dict, start: float) -> None:
        round_no = rec["round"]
        span = f"mentor_r{round_no}"
        labels = {"merge": "合并", "demote": "标疑下架", "replace": "凭证修正", "rehabilitate": "平反",
                  "recheck": "关联复核"}
        real_ops = [change for change in rec["applied_ops"] if change.get("op") != "propose"]
        for i, change in enumerate(real_ops):
            op = change["op"]
            tgt = change.get("target_id") or "+".join(change.get("target_ids", [])) or change.get("pattern")
            emitter.emit("ledger_revised", span_id=f"rev_r{round_no}_{i}", parent_id=span, agent="mentor",
                         title=f"账本修订 · {labels.get(op, op)} {tgt}",
                         status="warn" if op in ("demote", "replace", "recheck") else "ok", data=change)
        label = "轻审 + 深诊" if rec["diagnosed"] else "轻审"
        action = "介入纠偏" if rec["intervened"] else "观察"
        if rec["errors"]:
            label += " · " + "，".join(rec["errors"])
        emitter.emit("mentor_review", span_id=span, parent_id="lead", agent="mentor",
                     title=f"老师 R{round_no} · {label} · {action} · {rec['reason'][:56]}",
                     status="warn" if rec["intervened"] or rec["errors"] else "ok",
                     elapsed_ms=int((time.perf_counter() - start) * 1000), data=rec)

    def _checkpoint(step_name: str, state: FlowState, next_node: str) -> None:
        payload = serialize_checkpoint_state(
            state,
            citations=citations,
            budget=budget,
            tokens=tokens,
            dangling_repairs=metrics["dangling_repairs"],
            source_error_events=metrics["source_error_events"],
            hypothesis_checks=metrics["hypothesis_checks"],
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
        emitter.emit("node_start", span_id="brief_plan", agent="lead", title="拆解只读硬约束与待验猜测清单", status="running")
        brief, brief_fallback = await generate_brief(
            question=question, lead_llm=lead_llm, emitter=emitter, token_sink=_add_tokens,
        )
        obs.record("brief", brief=brief.model_dump(), fallback=brief_fallback)
        hyps = brief.hypotheses
        msgs: list[BaseMessage] = [HumanMessage(content=f"请研究并给出以下问题的唯一短客观答案（始终忠实硬约束，猜测须先核验）：\n{question}")]
        out: dict[str, Any] = {
            "brief": brief.model_dump(),
            "hypotheses": [h.model_dump() for h in hyps],
            "rejected_clues": [],
            "messages": msgs,
            "summary_text": "",
            "known_aliases": {},
            "subagent_results": [],
            "constraint_checklist": [],
            "chain_complete": False,
            "lead_round": 0,
            "done": False,
        }
        emitter.emit(
            "node_end",
            span_id="brief_plan",
            agent="lead",
            title=f"简报完成 · {len(brief.hard_constraints)} 条铁律 / {len(hyps)} 条待验猜测" + ("（解析回退原题保底）" if brief_fallback else ""),
            status="warn" if brief_fallback else "ok",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            data=brief.model_dump(),
        )
        _checkpoint("01_after_brief", {**state, **out}, next_node="lead_agent")
        _emit_progress_snapshot(
            emitter=emitter,
            brief_dict=out["brief"],
            hypotheses=out["hypotheses"],
            rejected_clues=out["rejected_clues"],
            existing_checklist=[],
            budget=budget,
            tokens=tokens,
            metrics=metrics,
        )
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

        brief_dict = state.get("brief") or {}
        hyps_list = state.get("hypotheses") or []
        rejected_list = state.get("rejected_clues") or []
        # 统一标尺排序：优先重试源报错项，同组内严格按 3 维几何平均分降序排布
        ordered_hyps = sorted(
            hyps_list,
            key=lambda h: (
                0 if (h.get("status") == "pending" and h.get("retry_priority")) else (1 if h.get("status") == "pending" else 2),
                -rubric_score(h),
            ),
        )
        cit_lines = [f"- [{c.id}] {'✓' if c.verified else '·'}{citation_quality_tag(c)} {c.title or c.url[:48]}" for c in citations.all_records()[-28:]]
        # v0.8.12 (PC-1): 动静分离保 Prefix Cache —— 整题恒定信息冻结进 SystemMessage，
        # 每轮动态变化的账本/索引/摘要/导师块改用末尾临时 HumanMessage 注入（不写入 FlowState["messages"]）
        static_question_block = ""
        if brief_dict.get("target_ref") or brief_dict.get("entities"):
            static_question_block += "\n\n【原题实体槽位与回指提示】\n" + json.dumps(
                {"entities": brief_dict.get("entities") or [], "target_ref": brief_dict.get("target_ref") or ""},
                ensure_ascii=False,
                sort_keys=True,
            )
        if re.search(r"[\u4e00-\u9fff]", state["question"]):
            static_question_block += "\n\n【语种平衡提示】：原题包含非英文表述，请避免连续多轮仅派单一外文方向探索，每轮尽量保留至少 1~2 次原题语种并行检索。"

        mg = (state.get("mentor_guidance") or "").strip()
        mentor_block = f"\n\n=== 外侧老师纠偏提醒 ===\n{mg}\n请优先评估并回应上述方向建议（或用新证据说明为何坚持原方向）。" if mg else ""
        last_review = previous_watch(state.get("mentor_reviews") or [])
        if last_review.get("method_advice") and not last_review.get("intervened"):
            mentor_block += "\n\n检索方法建议（不改变待验方向）\n" + last_review["method_advice"]
        elif not last_review.get("intervened") and last_review.get("on_track") == "ready_to_finish" and last_review.get("observed_guidance"):
            mentor_block += "\n\n外侧老师轻提醒（可评估收口）\n" + last_review["observed_guidance"]
        sys_msg = SystemMessage(
            content=lead_system.format(
                max_conc=cfg.guardrails.max_subagent_concurrency,
                skill_index=skills.render_index_prompt(),
                constraints_json=json.dumps(brief_dict.get("hard_constraints") or [], ensure_ascii=False, indent=2, sort_keys=True),
                static_question_block=static_question_block,
            )
        )
        dynamic_msg = HumanMessage(
            content=LEAD_DYNAMIC_TEMPLATE.format(
                hypotheses_json=json.dumps(ordered_hyps, ensure_ascii=False, indent=2, sort_keys=True),
                rejected_json=json.dumps(rejected_list, ensure_ascii=False, indent=2, sort_keys=True),
                summary_text=summary_text or "（暂无）",
                aliases_json=json.dumps(state.get("known_aliases") or {}, ensure_ascii=False, sort_keys=True),
                citation_index="\n".join(cit_lines) or "（暂无引用）",
                mentor_block=mentor_block,
            )
        )
        resp = await lead_with_tools.ainvoke([sys_msg] + messages + [dynamic_msg])
        _add_tokens(extract_token_usage(resp))
        if is_content_filtered(resp):
            emitter.emit(
                "lead_turn",
                span_id=span_id,
                parent_id="lead",
                agent="lead",
                title=f"Lead 第 {round_no} 轮触发模型服务端 content_filter（输出被清空）",
                status="error",
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                data={"round": round_no, "finish_reason": "content_filter", "budget": budget.snapshot()},
            )
            raise ContentFilterError(f"模型服务端触发 content_filter（输出被清空，phase=lead_r{round_no}）")
        messages.append(resp)

        tcs = getattr(resp, "tool_calls", None) or []
        obs.decision(round_no, messages, [sys_msg.content, dynamic_msg.content], tcs, budget, resp)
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
        started, tools_before, cits_before = time.perf_counter(), budget.tool_calls, len(citations.all_records())
        source_errors: list[dict] = []
        # 只有 task() 受 SubagentLimit 并发数量限制；verify_hypothesis 不算 subagent 数量！
        limited = enforce_subagent_limit(
            tcs,
            max_concurrency=cfg.guardrails.max_subagent_concurrency,
            max_explorers=cfg.guardrails.max_explorers_per_round,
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
        hypotheses = [dict(h) for h in (state.get("hypotheses") or [])]
        rejected_clues = [dict(rc) for rc in (state.get("rejected_clues") or [])]
        revision_log = list(state.get("revision_log") or [])
        mentor_reviews = list(state.get("mentor_reviews") or [])
        mentor_guidance = str(state.get("mentor_guidance") or "")
        mentor_drift_streak = int(state.get("mentor_drift_streak") or 0)
        mentor_last_status = str(state.get("mentor_last_status") or "")

        def _record_rejected(entry: Optional[dict[str, Any]]) -> None:
            if not entry:
                return
            pat = str(entry.get("pattern") or "").strip()
            cids_r = list(entry.get("citation_ids") or [])
            if not pat or not valid_refs(citations, cids_r):
                return
            if any(str(x.get("pattern") or "").strip().lower() == pat.lower() for x in rejected_clues):
                return
            rejected_clues.append(entry)
            emitter.emit(
                "rejected_clue_added",
                parent_id=span_id,
                agent="system",
                title=f"记录已证伪死胡同（后续禁止重搜）: {pat[:38]}",
                status="warn",
                data=entry,
            )

        verify_calls: list[dict[str, Any]] = []
        for tc in limited.other_calls:
            name = str(tc.get("name") or "")
            tc_id = str(tc.get("id") or f"tc_{name}")
            args = tc.get("args") or {}

            if name == "verify_hypothesis":
                verify_calls.append(tc)

            elif name == "add_hypothesis":
                item_dict, err_msg = register_hypothesis(
                    items=hypotheses,
                    rejected=rejected_clues,
                    history=revision_log,
                    claim=str(args.get("claim") or ""),
                    mapped_constraint=str(args.get("mapped_constraint") or ""),
                    suggested_query=str(args.get("suggested_query") or ""),
                    depends_on=args.get("depends_on"),
                    confidence=args.get("confidence", 3),
                    scope_reduction=args.get("scope_reduction", 3),
                    verifiability=args.get("verifiability", 3),
                    score_reason=str(args.get("score_reason") or ""),
                    proposed_by="lead",
                )
                if item_dict is None:
                    new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=json.dumps(
                        {"added": False, "reason": err_msg}, ensure_ascii=False)))
                else:
                    hid = item_dict["id"]
                    emitter.emit(
                        "hypothesis_added",
                        span_id=f"{span_id}_{hid}",
                        parent_id=span_id,
                        agent="lead",
                        title=f"新增待验猜测 {hid}: {item_dict['claim'][:40]}",
                        status="muted",
                        data=item_dict,
                    )
                    new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content=json.dumps({"added": True, "hypothesis_id": hid, "status": "pending"}, ensure_ascii=False)))

            elif name == "load_skill":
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
                cand_answer = str(args.get("final_answer") or "").strip()
                cand_rat = str(args.get("rationale") or "").strip()
                cand_cids = [str(c).strip() for c in (args.get("citation_ids") or []) if str(c).strip()]
                cand_checks = args.get("constraint_checklist") or []
                hard_c = brief_dict.get("hard_constraints") or []
                min_c = min(len(hard_c), 2) or 1
                is_complete, issues, norm_checks = validate_evidence_chain(
                    constraint_checklist=cand_checks,
                    citation_ids=cand_cids,
                    citations=citations,
                    min_constraints=min_c,
                    required_constraints=hard_c,
                )
                has_budget, _ = budget.check()
                # 仅在无硬错误（假引用/空引用/遗漏约束）时进入终审；旁支 unverified 交由终审老师裁决，不提前一刀切拦截
                hard_issues = [x for x in issues if "尚未证实（unverified）" not in x]
                gate = is_complete
                if not hard_issues and not has_budget:
                    is_complete = False  # 必须走收口终审，未审不能标记为完整
                if not hard_issues and has_budget:
                    aligned, m_issues, m_guidance, m_reason, resolved = await _run_mentor_align(
                        question=state["question"],
                        brief_dict=brief_dict,
                        final_answer=cand_answer,
                        rationale=cand_rat,
                        norm_checks=norm_checks,
                        round_no=round_no,
                        hypotheses=hypotheses,
                        extra_cids=cand_cids,
                        open_issues=previous_watch(mentor_reviews).get("open_issues"),
                    )
                    cand_key = _norm_constraint_key(cand_answer)
                    prev_substantive = [
                        r for r in mentor_reviews
                        if r.get("phase") == "final_align" and not r.get("aligned")
                        and r.get("reason") != "终审未完成"
                        and _norm_constraint_key(r.get("candidate_answer", "")) == cand_key
                    ]
                    mentor_reviews.append(
                        {"round": round_no, "phase": "final_align", "aligned": aligned, "reason": m_reason,
                         "candidate_answer": cand_answer, "issues": m_issues, "guidance": m_guidance,
                         "resolved_issues": resolved}
                    )
                    if not aligned:
                        is_complete = False
                        issues.extend(m_issues or [f"外侧老师终审驳回：{m_reason or '答案与原题要求未严格对齐'}"])
                        if m_guidance:
                            mentor_guidance = m_guidance
                        # 排除终审异常；同一候选若因相同未闭环缺口再次被驳回，或累计实审驳回 ≥3 次，则直接收口防死循环
                        prev_issue_keys = {_norm_constraint_key(x) for r in prev_substantive for x in (r.get("issues") or [])}
                        same_gap = bool(prev_issue_keys & {_norm_constraint_key(x) for x in m_issues})
                        force_accept_repeat = bool(
                            cand_answer and m_reason != "终审未完成"
                            and (len(prev_substantive) >= 2 or (len(prev_substantive) >= 1 and same_gap))
                        )
                    else:
                        is_complete = True
                        force_accept_repeat = False
                else:
                    force_accept_repeat = False
                obs.audit(round_no, cand_answer, cand_rat, cand_cids, cand_checks, citations,
                          is_complete, (not has_budget) or force_accept_repeat, issues, gate)
                if not is_complete and has_budget and not force_accept_repeat:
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
                                    "reason": "证据链尚不完整，代码门禁拒绝提前交卷！请针对下列缺口核验相关猜测或派 verifier 独立核验。",
                                    "issues": issues,
                                    "format_example": {
                                        "constraint": "<原样硬约束>",
                                        "status": "verified",
                                        "evidence": "<原文依据>",
                                        "citation_id": "C1",
                                    },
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

        # 2+1 信息增益节拍：单轮 verify_hypothesis 硬上限 2 条（底层用深度 verifier 子代理，不占 SubagentLimit 配额）
        kept_verify_calls = verify_calls[:2]
        dropped_verify_calls = verify_calls[2:]
        if dropped_verify_calls:
            emitter.emit(
                "middleware_block",
                parent_id=span_id,
                agent="lead",
                title=f"猜测核验单轮限流：保留信息增益最高的 2 条，暂缓 {len(dropped_verify_calls)} 条",
                status="warn",
                data={"kept": len(kept_verify_calls), "dropped": len(dropped_verify_calls)},
            )
            for tc in dropped_verify_calls:
                new_tool_msgs.append(
                    ToolMessage(
                        tool_call_id=str(tc.get("id") or "dropped_hyp"),
                        name="verify_hypothesis",
                        content=json.dumps(
                            {"ok": False, "reason": "按 2+1 节拍每轮最多并发核验 2 条最正交的高增益猜测，本条留待下轮重新梳理。"},
                            ensure_ascii=False,
                        ),
                    )
                )

        # 提取本轮正在核验的 2 条猜测作为临时避让范围，传给同批独立 explorer 专攻盲区
        hyp_by_id = {h["id"]: HypothesisItem.model_validate(h) for h in hypotheses if h.get("id")}
        avoid_scope: list[str] = []
        for tc in kept_verify_calls:
            hid = str((tc.get("args") or {}).get("hypothesis_id") or "").strip().upper()
            item = hyp_by_id.get(hid)
            if item is not None:
                avoid_scope.append(f"[{item.id}] {item.claim}")

        # 并发执行：≤2 条 verifier 猜测核验（不计 subagent_runs、不占 SubagentLimit）+ 独立 explorer/verifier 子代理
        brief_obj = ResearchBrief.model_validate({**brief_dict, "hypotheses": hypotheses})

        async def _run_verify(tc: dict[str, Any]):
            tc_id = str(tc.get("id") or "verify_hyp")
            args = tc.get("args") or {}
            hid = str(args.get("hypothesis_id") or "").strip().upper()
            q_hint = str(args.get("query") or "").strip()
            item = hyp_by_id.get(hid)
            if item is None:
                return ("hyp_missing", tc_id, hid)
            if budget.tool_calls >= cfg.guardrails.max_total_tool_calls:
                return ("budget_blocked", tc_id, "verify_hypothesis")
            updated, errs, als, rej, def_child = await verify_hypothesis_item(
                hypothesis=item,
                query=q_hint,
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
                rejected_clues=rejected_clues,
                cancel_event=cancel_event,
                dead_urls=dead_urls,
                url_cache=url_cache,
                compress_cache=compress_cache,
                seen_queries=seen_queries,
            )
            return ("hyp", tc_id, updated, errs, als, rej, def_child)

        async def _spawn_task(idx: int, tc: dict[str, Any]):
            tc_id = str(tc.get("id") or f"task_{round_no}_{idx}")
            args = tc.get("args") or {}
            atype = args.get("agent_type")
            if atype not in ("explorer", "verifier"):
                atype = "explorer"
            cmode = args.get("context_mode")
            if cmode not in ("isolated", "snapshot"):
                cmode = "isolated"
            if budget.tool_calls >= cfg.guardrails.max_total_tool_calls:
                return ("budget_blocked", tc_id, "task")
            budget.consume_tools(1)
            res, _extra = await run_subagent(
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
                rejected_clues=rejected_clues,
                avoid_scope=avoid_scope if atype == "explorer" else None,
                dead_urls=dead_urls,
                url_cache=url_cache,
                compress_cache=compress_cache,
                seen_queries=seen_queries,
                cancel_event=cancel_event,
            )
            return ("task", tc_id, res, _extra)

        coros = [_run_verify(tc) for tc in kept_verify_calls] + [
            _spawn_task(i, tc) for i, tc in enumerate(limited.kept_task_calls, start=1)
        ]
        real_round_queries: list[str] = []
        if coros:
            verify_q_by_tc = {
                str(tc.get("id") or f"v_{i}"): str((tc.get("args") or {}).get("query") or "").strip()
                for i, tc in enumerate(kept_verify_calls)
            }
            outcomes = await asyncio.gather(*coros, return_exceptions=True)
            for item in outcomes:
                if isinstance(item, Exception):
                    source_errors.append({"error": type(item).__name__})
                    continue
                kind = item[0]
                if kind == "budget_blocked":
                    _, tc_id, name = item
                    new_tool_msgs.append(ToolMessage(tool_call_id=tc_id, name=name, content='{"error":"tool_budget_exhausted"}'))
                elif kind == "hyp_missing":
                    _, tc_id, hid = item
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name="verify_hypothesis",
                            content=json.dumps({"ok": False, "reason": f"未找到猜测 ID: {hid}"}, ensure_ascii=False),
                        )
                    )
                elif kind == "hyp":
                    _, tc_id, updated, errs, als, rej, def_child = item
                    metrics["hypothesis_checks"] += 1
                    if errs:
                        source_errors.append({"id": updated.id, "errors": errs})
                        metrics["source_error_events"] += len(errs)
                    if rej:
                        _record_rejected(rej)
                    vq = verify_q_by_tc.get(tc_id) or str(updated.suggested_query or updated.claim).strip()
                    if vq:
                        real_round_queries.append(vq)
                    for k, vals in als.items():
                        dst = known_aliases.setdefault(k, [])
                        for v in vals:
                            if v not in dst:
                                dst.append(v)
                    for idx_h, h in enumerate(hypotheses):
                        if h.get("id") == updated.id:
                            if updated.status in ("discarded", "verified"):
                                updated.review_required = False
                            hypotheses[idx_h] = updated.model_dump()
                            break
                    split_note = ""
                    if def_child is not None:
                        child_id = next_id(hypotheses, revision_log)
                        child_item = HypothesisItem(id=child_id, **def_child)
                        hypotheses.append(child_item.model_dump())
                        split_note = child_id
                        emitter.emit(
                            "hypothesis_split",
                            parent_id=span_id,
                            agent="system",
                            title=f"部分落口 {updated.id} ✓ → 剩余部分暂放为 {child_id} [deferred]",
                            status="muted",
                            data={"parent_id": updated.id, "child": child_item.model_dump()},
                        )
                    payload_out = updated.model_dump()
                    if split_note:
                        payload_out["deferred_child_id"] = split_note
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name="verify_hypothesis",
                            content=json.dumps(payload_out, ensure_ascii=False),
                        )
                    )
                elif kind == "task":
                    _, tc_id, res, extra = item
                    metrics["subagent_runs"] += 1
                    if res.source_errors:
                        source_errors.append({"id": res.task_id, "errors": res.source_errors})
                        metrics["source_error_events"] += len(res.source_errors)
                    if res.agent_type == "verifier" and res.verdict == "rejected" and citations.has_valid_citations(res.citation_ids):
                        _record_rejected(
                            {
                                "pattern": res.instruction[:80],
                                "reason": res.summary[:180],
                                "citation_ids": res.citation_ids,
                                "source": res.task_id,
                            }
                        )
                    split_meta: dict[str, str] = {}
                    if res.agent_type == "verifier" and res.verdict == "insufficient":
                        confirmed_sub = str((extra or {}).get("confirmed_subclaim") or "").strip()[:200]
                        remaining_sub = str((extra or {}).get("remaining_subclaim") or "").strip()[:200]
                        rw_qs = [str(q).strip() for q in ((extra or {}).get("rewrite_queries") or []) if str(q).strip()][:3]
                        if confirmed_sub and remaining_sub and citations.has_valid_citations(res.citation_ids):
                            conf_key = _claim_key(confirmed_sub)
                            existing_conf = next(
                                (h for h in hypotheses if _claim_key(h.get("claim", "")) == conf_key),
                                None,
                            )
                            parent_hid = ""
                            if existing_conf is not None:
                                parent_hid = str(existing_conf.get("id") or "")
                                if existing_conf.get("status") in ("pending", "deferred", "stale"):
                                    existing_conf["status"] = "verified"
                                    existing_conf["retry_priority"] = False
                                    existing_conf["review_required"] = False
                                    existing_conf["citation_ids"] = list(
                                        dict.fromkeys((existing_conf.get("citation_ids") or []) + res.citation_ids)
                                    )
                                    existing_conf["evidence"] = f"已落口证实（{res.task_id}）：{confirmed_sub}（剩余部分已拆出暂放待唤起）"[:240]
                                    citations.mark_verified(res.citation_ids)
                                elif existing_conf.get("status") == "verified":
                                    citations.mark_verified(res.citation_ids)
                                else:
                                    parent_hid = ""
                            else:
                                conf_item, _ = register_hypothesis(
                                    items=hypotheses,
                                    rejected=rejected_clues,
                                    history=revision_log,
                                    claim=confirmed_sub,
                                    suggested_query="",
                                    proposed_by="lead",
                                )
                                if conf_item is not None:
                                    parent_hid = str(conf_item["id"])
                                    conf_item["status"] = "verified"
                                    conf_item["citation_ids"] = list(dict.fromkeys(res.citation_ids))
                                    conf_item["evidence"] = f"已落口证实（{res.task_id}）：{confirmed_sub}（剩余部分已拆出暂放待唤起）"[:240]
                                    citations.mark_verified(res.citation_ids)
                            if parent_hid:
                                rem_key = _claim_key(remaining_sub)
                                existing_rem = next(
                                    (h for h in hypotheses if _claim_key(h.get("claim", "")) == rem_key),
                                    None,
                                )
                                if existing_rem is None:
                                    rem_item, _ = register_hypothesis(
                                        items=hypotheses,
                                        rejected=rejected_clues,
                                        history=revision_log,
                                        claim=remaining_sub,
                                        suggested_query=rw_qs[0] if rw_qs else remaining_sub,
                                        proposed_by="lead",
                                    )
                                    if rem_item is not None:
                                        rem_item["parent_id"] = parent_hid
                                        rem_item["status"] = "deferred"
                                        rem_item["rewrite_queries"] = rw_qs
                                        rem_item["evidence"] = f"拆自 {parent_hid}（{res.task_id}）未证实部分，遇新线索可唤起重验"
                                        rem_item["citation_ids"] = []
                                        split_meta = {
                                            "confirmed_hypothesis_id": parent_hid,
                                            "deferred_child_id": str(rem_item["id"]),
                                        }
                                        emitter.emit(
                                            "hypothesis_split",
                                            parent_id=span_id,
                                            agent="system",
                                            title=f"部分落口 {parent_hid} ✓ → 剩余部分暂放为 {rem_item['id']} [deferred]",
                                            status="muted",
                                            data={"parent_id": parent_hid, "child": dict(rem_item), "source": res.task_id},
                                        )
                    for k, vals in res.aliases.items():
                        dst = known_aliases.setdefault(k, [])
                        for v in vals:
                            if v not in dst:
                                dst.append(v)
                    sub_results.append(res.model_dump())
                    for eq in (res.executed_queries or []):
                        if eq:
                            real_round_queries.append(eq)
                    task_payload = res.model_dump()
                    if split_meta:
                        task_payload.update(split_meta)
                    new_tool_msgs.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            name="task",
                            content=json.dumps(task_payload, ensure_ascii=False),
                        )
                    )

        brief_dict["hypotheses"] = hypotheses
        # 自动唤起机制：本轮若有新线索/候选命中了 deferred（暂放）猜测中的关键词，则唤醒回 pending（优先重试）
        new_blob = " ".join(
            [str(r.get("summary") or "") for r in sub_results[-3:]]
            + [c for r in sub_results[-3:] for c in (r.get("candidates") or [])]
            + [v for vals in known_aliases.values() for v in vals]
        ).lower()
        if new_blob.strip():
            for h in hypotheses:
                if h.get("status") != "deferred":
                    continue
                tokens_h = [
                    tok for tok in re.findall(r"[a-zA-Z0-9]{3,}|[\u4e00-\u9fff]{2,}", str(h.get("claim") or ""))
                ]
                hits = [t for t in set(tokens_h) if t.lower() in new_blob]
                if len(hits) >= 2:
                    # 唤起回 pending 按正常 rubric 排序，不设 retry_priority（该标志仅留给源报错重试）
                    h["status"] = "pending"
                    emitter.emit(
                        "hypothesis_awoken",
                        parent_id=span_id,
                        agent="system",
                        title=f"唤起暂放猜测 {h['id']}（命中新线索: {', '.join(hits[:3])}）",
                        status="ok",
                        data={"hypothesis_id": h["id"], "hits": hits[:5]},
                    )
        brief_dict["hypotheses"] = hypotheses
        obs.before_review(round_no, hypotheses, rejected_clues, new_tool_msgs, citations, cits_before, budget)
        if not done_flag:
            review_start = time.perf_counter()
            # v0.8.1: 基于子代理与核验器真实执行过的搜索词统计语种（修复此前误统计 Lead 中文 instruction 的 Bug）
            round_queries = list(real_round_queries) or [
                str((tc.get("args") or {}).get("query") or (tc.get("args") or {}).get("instruction")
                    or (tc.get("args") or {}).get("hypothesis_id") or "")[:200]
                for tc in tcs if tc.get("name") in ("verify_hypothesis", "task")
            ]
            lang_counts = {
                "zh": sum(1 for q in round_queries if re.search(r"[\u4e00-\u9fff]", q)),
                "en": sum(1 for q in round_queries if q and not re.search(r"[\u4e00-\u9fff]", q)),
            }
            facts = {
                "tool_calls": budget.tool_calls - tools_before,
                "tools_total": budget.tool_calls, "tools_limit": cfg.guardrails.max_total_tool_calls,
                "elapsed_ms": int((review_start - started) * 1000),
                "new_citation_ids": [r.id for r in citations.all_records()[cits_before:]],
                "source_errors": source_errors,
                "queries": round_queries[:16],
                "query_lang_counts": lang_counts,
                "results": [{k: r.get(k) for k in ("status", "verdict", "citation_ids", "summary")}
                            for r in sub_results[len(state.get("subagent_results") or []):]],
            }
            hypotheses, rejected_clues, watch_rec = await review_round(
                ask=_ask_mentor, can_diagnose=lambda: budget.check()[0],
                question=state["question"], constraints=brief_dict.get("hard_constraints") or [],
                summary=state.get("summary_text") or "", previous_items=state.get("hypotheses") or [],
                hypotheses=hypotheses, rejected_clues=rejected_clues, history=revision_log,
                reviews=mentor_reviews, citations=citations, facts=facts, round_no=round_no,
                prev_streak=mentor_drift_streak)
            _emit_watch(watch_rec, review_start)
            mentor_last_status = watch_rec["on_track"]
            mentor_guidance = watch_rec["guidance"]
            mentor_drift_streak = watch_rec["streak"]
            brief_dict["hypotheses"] = hypotheses
            revision_log.extend(watch_rec["applied_ops"])
            mentor_reviews.append(watch_rec)
        obs.record("outcome", round=round_no, ledger=hypotheses, rejected=rejected_clues,
                   results=[m.content for m in new_tool_msgs], reviews=[r for r in mentor_reviews if r.get("round") == round_no])
        messages.extend(new_tool_msgs)
        out: dict[str, Any] = {
            "brief": brief_dict,
            "hypotheses": hypotheses,
            "rejected_clues": rejected_clues,
            "revision_log": revision_log,
            "mentor_reviews": mentor_reviews,
            "mentor_guidance": mentor_guidance,
            "mentor_drift_streak": mentor_drift_streak,
            "mentor_last_status": mentor_last_status,
            "messages": messages,
            "known_aliases": known_aliases,
            "subagent_results": sub_results,
            "done": done_flag,
            "final_answer": final_answer,
            "rationale": rationale,
            "citation_ids": citation_ids,
            "constraint_checklist": constraint_checklist,
            "chain_complete": chain_complete,
        }
        _checkpoint(
            f"{round_no + 1:02d}_after_lead_r{round_no}",
            {**state, **out},
            next_node="finalize_answer" if done_flag else "lead_agent",
        )
        _emit_progress_snapshot(
            emitter=emitter,
            brief_dict=brief_dict,
            hypotheses=hypotheses,
            rejected_clues=rejected_clues,
            existing_checklist=constraint_checklist,
            budget=budget,
            tokens=tokens,
            metrics=metrics,
            revision_log=revision_log,
            mentor_reviews=mentor_reviews,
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
        brief_dict = state.get("brief") or {}
        hard_constraints = brief_dict.get("hard_constraints") or []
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
            f"[{c.id}] {'✓' if c.verified else '·'}{citation_quality_tag(c)} {c.title} | {c.url} | {c.quote[:160]}"
            for c in citations.all_records()
        ) or "（无引用）"
        prompt = FINALIZE_PROMPT.format(
            question=state["question"],
            answer_format=brief_dict.get("answer_format") or "短客观答案",
            constraints_json=json.dumps(hard_constraints, ensure_ascii=False),
            hypotheses_json=json.dumps(state.get("hypotheses") or [], ensure_ascii=False),
            summary_text=state.get("summary_text") or "（无）",
            subagent_summary=json.dumps(sub_digest, ensure_ascii=False, indent=2),
            citations_text=cit_text,
        )
        resp = await lead_llm.ainvoke([HumanMessage(content=prompt)])
        _add_tokens(extract_token_usage(resp))
        if is_content_filtered(resp):
            emitter.emit(
                "node_end",
                span_id="finalize",
                agent="lead",
                title="终审收口触发模型服务端 content_filter（输出被清空）",
                status="error",
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                data={"phase": "finalize", "finish_reason": "content_filter"},
            )
            raise ContentFilterError("模型服务端触发 content_filter（输出被清空，phase=finalize）")
        obj = _parse_json_dict(str(getattr(resp, "content", "") or "")) or {}
        ans = str(obj.get("final_answer") or "").strip()
        rat = str(obj.get("rationale") or "").strip()
        cids = [str(c).strip() for c in (obj.get("citation_ids") or []) if str(c).strip()]
        checks_raw = obj.get("constraint_checklist") or []
        min_c = min(len(hard_constraints), 2) or 1
        is_complete, issues, norm_checks = validate_evidence_chain(
            constraint_checklist=checks_raw,
            citation_ids=cids,
            citations=citations,
            min_constraints=min_c,
            required_constraints=hard_constraints,
        )
        gate, original_rat = is_complete, rat
        mentor_reviews_fin = list(state.get("mentor_reviews") or [])
        if not ans:
            is_complete = False
            issues.append("未生成答案")
        else:
            aligned, m_issues, m_guidance, m_reason, resolved = await _run_mentor_align(
                question=state["question"],
                brief_dict=brief_dict,
                final_answer=ans,
                rationale=rat,
                norm_checks=norm_checks,
                round_no=int(state.get("lead_round", 0)),
                hypotheses=state.get("hypotheses") or [],
                extra_cids=cids,
                open_issues=previous_watch(mentor_reviews_fin).get("open_issues"),
            )
            mentor_reviews_fin.append(
                {"round": int(state.get("lead_round", 0)), "phase": "final_align", "aligned": aligned, "reason": m_reason,
                 "issues": m_issues, "guidance": m_guidance, "resolved_issues": resolved}
            )
            if not aligned:
                is_complete = False
                issues.extend(m_issues or [f"外侧老师终审未通过：{m_reason}"])
                rat = (rat + f"\n[外侧老师终审提示] {m_reason}").strip()
        obs.audit(int(state.get("lead_round", 0)), ans, original_rat, cids, checks_raw, citations,
                  is_complete, True, issues, gate)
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
            "mentor_reviews": mentor_reviews_fin,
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
        hypotheses=cp.get("hypotheses") or [],
        rejected_clues=cp.get("rejected_clues") or [],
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
        revision_log=cp.get("revision_log") or [],
        mentor_reviews=cp.get("mentor_reviews") or [],
        mentor_guidance=cp.get("mentor_guidance", ""),
        mentor_drift_streak=int(cp.get("mentor_drift_streak", 0)),
        mentor_last_status=cp.get("mentor_last_status", ""),
    )
